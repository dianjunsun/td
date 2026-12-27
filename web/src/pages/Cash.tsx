import { useEffect, useState } from "react";
import type { Gate } from "../App";
import { api } from "../api";
import { money } from "../format";

type Person = { id: string; username: string; admin: boolean };

type Flow = {
  id: number;
  kind: "in" | "out";
  kind_label: string;
  contributor: string;
  occurred_at: string;
  amount: number;
  note: string;
};

type Contributor = {
  name: string;
  contributed: number;
  withdrawn: number;
  net: number;
  last_at: string;
};

type HistoryPnl = {
  id: number;
  occurred_on: string;
  cash_delta: number;
  kind: "profit" | "loss";
  kind_label: string;
  amount: number;
  note: string;
};

type Book = {
  cash: number;
  contributed: number;
  withdrawn: number;
  net: number;
  trade_cash: number;
  dividend: number;
  history_pnl: number;
  opening: number;
  principal: number;
  units: number;
  contributors: Contributor[];
  flows: Flow[];
  history: HistoryPnl[];
};

function nowLocal(): string {
  const day = new Date();
  const pad = (value: number) => String(value).padStart(2, "0");
  return `${day.getFullYear()}-${pad(day.getMonth() + 1)}-${pad(day.getDate())}T${pad(day.getHours())}:${pad(day.getMinutes())}`;
}

function stamp(value: string): string {
  return value.replace("T", " ").slice(0, 16);
}

export function CashPage({ gate }: { gate: Gate }) {
  const [owner, setOwner] = useState("");
  const [people, setPeople] = useState<Person[]>([]);
  const [book, setBook] = useState<Book | null>(null);
  const [editing, setEditing] = useState<Flow | null>(null);
  const [contributor, setContributor] = useState("");
  const [occurredAt, setOccurredAt] = useState(nowLocal);
  const [kind, setKind] = useState<"in" | "out">("in");
  const [amount, setAmount] = useState("");
  const [note, setNote] = useState("");
  const [saving, setSaving] = useState(false);
  const [busy, setBusy] = useState<number | null>(null);
  const tradeDay = gate.snap.account.last_trading_day || gate.asOf;
  const [histCode, setHistCode] = useState("");
  const [histAsset, setHistAsset] = useState("large_cap");
  const [buyDay, setBuyDay] = useState(tradeDay);
  const [buyPrice, setBuyPrice] = useState("");
  const [buyQty, setBuyQty] = useState("");
  const [sellDay, setSellDay] = useState("");
  const [sellPrice, setSellPrice] = useState("");
  const [sellQty, setSellQty] = useState("");
  const [pnlDay, setPnlDay] = useState(tradeDay);
  const [pnlKind, setPnlKind] = useState<"profit" | "loss">("loss");
  const [pnlAmount, setPnlAmount] = useState("");
  const [pnlNote, setPnlNote] = useState("");
  const closed = (owner ? [] : gate.snap.plans).filter((item) => item.view.shares <= 0 && item.fills.length > 0);

  async function load(nextOwner = owner) {
    const query = nextOwner ? `?owner_id=${encodeURIComponent(nextOwner)}` : "";
    const data = await api<Book>(`/api/capital${query}`);
    setBook(data);
  }

  useEffect(() => {
    if (!gate.admin) return;
    api<Person[]>("/api/users").then(setPeople).catch((error) => gate.report(error));
  }, [gate.admin]);

  useEffect(() => {
    load().catch((error) => gate.report(error));
  }, [owner, gate.snap.account.cash]);

  function fill(flow: Flow | null) {
    setEditing(flow);
    setContributor(flow?.contributor || "");
    setOccurredAt(flow ? flow.occurred_at.slice(0, 16) : nowLocal());
    setKind(flow?.kind || "in");
    setAmount(flow ? String(flow.amount) : "");
    setNote(flow?.note || "");
  }

  async function save() {
    const next = Number(amount);
    if (!contributor.trim() || !occurredAt || amount.trim() === "" || Number.isNaN(next) || next <= 0) {
      gate.report(new Error("出资人、时间和金额都要填，金额要大于 0。"));
      return;
    }
    setSaving(true);
    try {
      const payload = {
        contributor: contributor.trim(),
        occurred_at: occurredAt,
        kind,
        amount: next,
        note: note.trim(),
        owner_id: owner,
      };
      const path = editing ? `/api/capital/${editing.id}` : "/api/capital";
      const data = await api<Book>(path, { method: editing ? "PATCH" : "POST", body: JSON.stringify(payload) });
      setBook(data);
      gate.report("");
      if (!owner) await gate.reload();
      fill(null);
    } catch (error) {
      gate.report(error);
    } finally {
      setSaving(false);
    }
  }

  async function withdraw(flow: Flow) {
    if (!window.confirm(`撤回 ${flow.contributor} 的这笔${flow.kind_label}？`)) return;
    setBusy(flow.id);
    try {
      const query = owner ? `?owner_id=${encodeURIComponent(owner)}` : "";
      const data = await api<Book>(`/api/capital/${flow.id}/withdraw${query}`, { method: "POST" });
      setBook(data);
      if (editing?.id === flow.id) fill(null);
      gate.report("");
      if (!owner) await gate.reload();
    } catch (error) {
      gate.report(error);
    } finally {
      setBusy(null);
    }
  }

  return (
    <section className="card">
      <div className="top">
        <h2>现金</h2>
        {gate.admin ? (
          <label className="asof">账本
            <select value={owner} onChange={(event) => { setOwner(event.target.value); fill(null); }}>
              <option value="">我的</option>
              {people.filter((item) => item.username).map((item) => (
                <option key={item.id} value={item.id}>{item.username}</option>
              ))}
            </select>
          </label>
        ) : null}
      </div>
      <p className="hint">当前现金等于期初现金、净出资、买卖净额、分红到账和历史盈亏。历史补记不改当前现金，只把录入前已经发生的买卖和盈亏补进期初，这样净值能反映以前的结果。实收资本是份额：期初现金按单位净值 1.0000 计入，之后的出资和撤资按当时单位净值折算。仓位页的单位净值等于资产净值除以这里的实收资本。</p>
      <div className="summary">
        <div><div className="hint">当前现金</div><div className="stat">{money(book?.cash)}</div></div>
        <div><div className="hint">期初现金</div><div className="stat">{money(book?.opening)}</div><div className="hint">记出资之前已在账上</div></div>
        <div><div className="hint">累计出资</div><div className="stat">{money(book?.contributed)}</div></div>
        <div><div className="hint">累计撤资</div><div className="stat">{money(book?.withdrawn)}</div></div>
        <div><div className="hint">净出资</div><div className="stat">{money(book?.net)}</div></div>
        <div><div className="hint">实收资本</div><div className="stat">{money(book?.units)}</div><div className="hint">份额，进出按当时净值折算</div></div>
        <div><div className="hint">买卖净额</div><div className="stat">{money(book?.trade_cash)}</div><div className="hint">卖出减去买入</div></div>
        <div><div className="hint">分红到账</div><div className="stat">{money(book?.dividend)}</div><div className="hint">现金分红，不算出资</div></div>
        <div><div className="hint">历史盈亏</div><div className="stat">{money(book?.history_pnl)}</div><div className="hint">补记的现金盈亏，不改当前现金</div></div>
      </div>

      <h3>{editing ? "修改这笔" : "记一笔"}</h3>
      <div className="grid">
        <label>出资人
          <input value={contributor} onChange={(event) => setContributor(event.target.value)} placeholder="姓名" />
        </label>
        <label>时间
          <input type="datetime-local" value={occurredAt} onChange={(event) => setOccurredAt(event.target.value)} />
        </label>
        <label>方向
          <select value={kind} onChange={(event) => setKind(event.target.value as "in" | "out")}>
            <option value="in">出资</option>
            <option value="out">撤资</option>
          </select>
        </label>
        <label>金额
          <input value={amount} inputMode="decimal" onChange={(event) => setAmount(event.target.value)} placeholder="0.00" />
        </label>
        <label className="span-2">备注
          <input value={note} onChange={(event) => setNote(event.target.value)} placeholder="可选" />
        </label>
      </div>
      <div className="row">
        <button className="btn" type="button" disabled={saving} onClick={save}>{saving ? "保存中…" : editing ? "保存修改" : "记入"}</button>
        {editing ? <button className="btn secondary" type="button" onClick={() => fill(null)}>取消</button> : null}
      </div>

      <h3>出资人</h3>
      <div className="table-wrap">
        <table>
          <thead>
            <tr><th>出资人</th><th className="num">出资</th><th className="num">撤资</th><th className="num">净额</th><th>最近时间</th></tr>
          </thead>
          <tbody>
            {(book?.contributors || []).map((item) => (
              <tr key={item.name}>
                <td>{item.name}</td>
                <td className="num">{money(item.contributed)}</td>
                <td className="num">{money(item.withdrawn)}</td>
                <td className="num">{money(item.net)}</td>
                <td>{stamp(item.last_at)}</td>
              </tr>
            ))}
            {book && book.contributors.length === 0 ? <tr><td colSpan={5}>还没有出资记录。</td></tr> : null}
          </tbody>
        </table>
      </div>

      <h3>明细</h3>
      <div className="table-wrap">
        <table>
          <thead>
            <tr><th>时间</th><th>出资人</th><th>方向</th><th className="num">金额</th><th>备注</th><th></th></tr>
          </thead>
          <tbody>
            {(book?.flows || []).map((flow) => (
              <tr key={flow.id}>
                <td>{stamp(flow.occurred_at)}</td>
                <td>{flow.contributor}</td>
                <td>{flow.kind_label}</td>
                <td className="num">{money(flow.amount)}</td>
                <td>{flow.note || "—"}</td>
                <td>
                  <div className="row">
                    <button className="btn secondary" type="button" onClick={() => fill(flow)}>修改</button>
                    <button className="btn secondary" type="button" disabled={busy === flow.id} onClick={() => withdraw(flow)}>撤回</button>
                  </div>
                </td>
              </tr>
            ))}
            {book && book.flows.length === 0 ? <tr><td colSpan={6}>还没有明细。</td></tr> : null}
          </tbody>
        </table>
      </div>

      <h3>补记历史成交</h3>
      <p className="hint">录入系统前已经发生、但还没记进账本的买卖。当前现金已经包含这些结果，所以这里不再加减现金。已经清仓的股票也会留在仓位里，并计入净值。同一笔亏损不要既补成交又补历史盈亏。</p>
      <div className="grid">
        <label>代码
          <input value={histCode} onChange={(event) => setHistCode(event.target.value)} placeholder="6 位代码" />
        </label>
        <label>股票类型
          <select value={histAsset} onChange={(event) => setHistAsset(event.target.value)}>
            <option value="large_cap">大型公司</option>
            <option value="growth">成长股</option>
            <option value="high_vol">高波动</option>
            <option value="broad_etf">宽基 ETF</option>
            <option value="sector_etf">行业 ETF</option>
          </select>
        </label>
        <label>买入日期<input type="date" value={buyDay} onChange={(event) => setBuyDay(event.target.value)} /></label>
        <label>买入价格<input value={buyPrice} inputMode="decimal" onChange={(event) => setBuyPrice(event.target.value)} /></label>
        <label>买入数量<input value={buyQty} inputMode="decimal" onChange={(event) => setBuyQty(event.target.value)} /></label>
        <label>卖出日期<input type="date" value={sellDay} onChange={(event) => setSellDay(event.target.value)} /></label>
        <label>卖出价格<input value={sellPrice} inputMode="decimal" onChange={(event) => setSellPrice(event.target.value)} /></label>
        <label>卖出数量<input value={sellQty} inputMode="decimal" onChange={(event) => setSellQty(event.target.value)} /></label>
      </div>
      <div className="row">
        <button className="btn" type="button" disabled={saving} onClick={async () => {
          const fills = [{ side: "buy", trade_date: buyDay, price: Number(buyPrice), shares: Number(buyQty) }];
          if (sellDay || sellPrice || sellQty) fills.push({ side: "sell", trade_date: sellDay, price: Number(sellPrice), shares: Number(sellQty) });
          if (!histCode.trim() || fills.some((item) => !item.trade_date || !(item.price > 0) || !(item.shares > 0))) {
            gate.report(new Error("代码、日期、价格和数量都要填。"));
            return;
          }
          setSaving(true);
          try {
            await api("/api/capital/history", {
              method: "POST",
              body: JSON.stringify({
                code: histCode.trim(),
                asset_type: histAsset,
                source: gate.quoteSource,
                owner_id: owner,
                fills,
              }),
            });
            await load();
            gate.report("");
            if (!owner) await gate.reload();
            setBuyPrice("");
            setBuyQty("");
            setSellDay("");
            setSellPrice("");
            setSellQty("");
          } catch (error) {
            gate.report(error);
          } finally {
            setSaving(false);
          }
        }}>补记成交</button>
      </div>

      <h3>补记历史盈亏</h3>
      <p className="hint">以前现金上已经发生、又对不上某一笔股票成交的盈亏。例如历史上现金 1000 万，录入时只剩 800 万，这里记一笔历史亏损 200 万，期初回到 1000 万，净值就是 0.8。当前现金保持录入时的数字。</p>
      <div className="grid">
        <label>日期<input type="date" value={pnlDay} onChange={(event) => setPnlDay(event.target.value)} /></label>
        <label>方向
          <select value={pnlKind} onChange={(event) => setPnlKind(event.target.value as "profit" | "loss")}>
            <option value="loss">历史亏损</option>
            <option value="profit">历史盈利</option>
          </select>
        </label>
        <label>金额<input value={pnlAmount} inputMode="decimal" onChange={(event) => setPnlAmount(event.target.value)} /></label>
        <label className="span-2">备注<input value={pnlNote} onChange={(event) => setPnlNote(event.target.value)} placeholder="可选" /></label>
      </div>
      <div className="row">
        <button className="btn" type="button" disabled={saving} onClick={async () => {
          const next = Number(pnlAmount);
          if (!pnlDay || !(next > 0)) {
            gate.report(new Error("日期和金额都要填，金额要大于 0。"));
            return;
          }
          setSaving(true);
          try {
            const data = await api<Book>("/api/capital/history-pnl", {
              method: "POST",
              body: JSON.stringify({ occurred_on: pnlDay, kind: pnlKind, amount: next, note: pnlNote.trim(), owner_id: owner }),
            });
            setBook(data);
            setPnlAmount("");
            setPnlNote("");
            gate.report("");
            if (!owner) await gate.reload();
          } catch (error) {
            gate.report(error);
          } finally {
            setSaving(false);
          }
        }}>补记盈亏</button>
      </div>
      <div className="table-wrap">
        <table>
          <thead>
            <tr><th>日期</th><th>方向</th><th className="num">金额</th><th>备注</th><th></th></tr>
          </thead>
          <tbody>
            {(book?.history || []).map((row) => (
              <tr key={row.id}>
                <td>{row.occurred_on}</td>
                <td>{row.kind_label}</td>
                <td className="num">{money(row.amount)}</td>
                <td>{row.note || "—"}</td>
                <td>
                  <button className="btn secondary" type="button" disabled={busy === row.id} onClick={async () => {
                    if (!window.confirm(`撤回这笔${row.kind_label}？`)) return;
                    setBusy(row.id);
                    try {
                      const query = owner ? `?owner_id=${encodeURIComponent(owner)}` : "";
                      const data = await api<Book>(`/api/capital/history-pnl/${row.id}/withdraw${query}`, { method: "POST" });
                      setBook(data);
                      gate.report("");
                      if (!owner) await gate.reload();
                    } catch (error) {
                      gate.report(error);
                    } finally {
                      setBusy(null);
                    }
                  }}>撤回</button>
                </td>
              </tr>
            ))}
            {book && (book.history || []).length === 0 ? <tr><td colSpan={5}>还没有历史盈亏。</td></tr> : null}
          </tbody>
        </table>
      </div>

      {closed.length ? (
        <>
          <h3>已清仓</h3>
          <div className="table-wrap">
            <table>
              <thead>
                <tr><th>仓位</th><th>建仓</th><th>清仓</th><th className="num">已实现盈亏</th></tr>
              </thead>
              <tbody>
                {closed.map((plan) => (
                  <tr key={plan.id}>
                    <td>{plan.code} {plan.name}</td>
                    <td>{plan.opened_on || plan.fills[0]?.trade_date || "—"}</td>
                    <td>{plan.closed_on || plan.view.flat_date || "—"}</td>
                    <td className="num">{money(plan.view.realized_pnl)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      ) : null}
    </section>
  );
}
