import { useEffect, useMemo, useState } from "react";
import type { Gate } from "../App";
import { api, apiBlob } from "../api";

const PERIOD_KEY = "td-weekly-period";
const FROM_KEY = "td-weekly-from";
const TO_KEY = "td-weekly-to";
const PERIODS = ["all", "4", "12", "26", "year", "custom"] as const;
type WeekPeriod = typeof PERIODS[number];

type Person = { id: string; username: string; admin: boolean };

type WeekItem = {
  week_start: string;
  first_day: string;
  last_day: string;
  filled: boolean;
  updated_at: string | null;
  preview: string;
  image_count: number;
};

type WeekImage = { id: number; filename: string; mime: string; size: number };

type WeekNote = {
  week_start: string;
  first_day: string;
  last_day: string;
  body: string;
  updated_at: string | null;
  images: WeekImage[];
};

function weekLabel(item: { first_day: string; last_day: string }) {
  return item.first_day === item.last_day ? item.first_day : `${item.first_day} 至 ${item.last_day}`;
}

function storedPeriod(): WeekPeriod {
  const raw = localStorage.getItem(PERIOD_KEY) || "26";
  return (PERIODS as readonly string[]).includes(raw) ? raw as WeekPeriod : "26";
}

function periodWindow(period: WeekPeriod, asOf: string, from: string, to: string, weeks: WeekItem[]) {
  if (period === "all") return { from: "", to: "" };
  if (period === "year") return { from: `${asOf.slice(0, 4)}-01-01`, to: `${asOf.slice(0, 4)}-12-31` };
  if (period === "custom") return { from, to };
  const count = Number(period);
  const ordered = [...weeks].sort((a, b) => b.week_start.localeCompare(a.week_start));
  const anchor = ordered.find((item) => asOf >= item.first_day && asOf <= item.last_day) || ordered[0];
  if (!anchor) return { from: asOf, to: asOf };
  const index = ordered.findIndex((item) => item.week_start === anchor.week_start);
  const slice = ordered.slice(index, index + count);
  const oldest = slice[slice.length - 1] || anchor;
  return { from: oldest.first_day, to: anchor.last_day };
}

function overlaps(item: WeekItem, from: string, to: string) {
  if (from && item.last_day < from) return false;
  if (to && item.first_day > to) return false;
  return true;
}

function readFile(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ""));
    reader.onerror = () => reject(new Error("图片读不出来"));
    reader.readAsDataURL(file);
  });
}

export function WeeklyPage({ gate }: { gate: Gate }) {
  const [owner, setOwner] = useState("");
  const [people, setPeople] = useState<Person[]>([]);
  const [weeks, setWeeks] = useState<WeekItem[]>([]);
  const [weekStart, setWeekStart] = useState("");
  const [note, setNote] = useState<WeekNote | null>(null);
  const [body, setBody] = useState("");
  const [urls, setUrls] = useState<Record<number, string>>({});
  const [saving, setSaving] = useState(false);
  const [period, setPeriod] = useState<WeekPeriod>(storedPeriod);
  const [from, setFrom] = useState(() => localStorage.getItem(FROM_KEY) || "");
  const [to, setTo] = useState(() => localStorage.getItem(TO_KEY) || "");

  async function loadList(nextOwner = owner, asOf = gate.asOf) {
    const params = new URLSearchParams();
    params.set("as_of", asOf);
    if (nextOwner) params.set("owner_id", nextOwner);
    const data = await api<{ current: WeekItem; weeks: WeekItem[] }>(`/api/weekly?${params}`);
    setWeeks(data.weeks);
    return data;
  }

  async function loadWeek(start: string, nextOwner = owner) {
    const suffix = nextOwner ? `?owner_id=${encodeURIComponent(nextOwner)}` : "";
    const data = await api<WeekNote>(`/api/weekly/${start}${suffix}`);
    setNote(data);
    setBody(data.body);
    setWeekStart(data.week_start);
    return data;
  }

  useEffect(() => {
    if (!gate.admin) return;
    api<Person[]>("/api/users").then(setPeople).catch((error) => gate.report(error));
  }, [gate.admin]);

  useEffect(() => {
    let stopped = false;
    loadList()
      .then((data) => {
        if (stopped) return;
        const hit = data.weeks.find((item) => gate.asOf >= item.first_day && gate.asOf <= item.last_day)
          || data.weeks.find((item) => item.week_start === data.current.week_start)
          || data.weeks[0];
        if (hit) return loadWeek(hit.week_start);
      })
      .catch((error) => { if (!stopped) gate.report(error); });
    return () => { stopped = true; };
  }, [owner, gate.asOf]);

  useEffect(() => {
    let stopped = false;
    const created: string[] = [];
    async function loadImages() {
      const next: Record<number, string> = {};
      for (const image of note?.images || []) {
        const suffix = owner ? `?owner_id=${encodeURIComponent(owner)}` : "";
        const blob = await apiBlob(`/api/weekly/images/${image.id}${suffix}`);
        if (stopped) return;
        const url = URL.createObjectURL(blob);
        created.push(url);
        next[image.id] = url;
      }
      if (!stopped) setUrls(next);
    }
    loadImages().catch((error) => { if (!stopped) gate.report(error); });
    return () => {
      stopped = true;
      created.forEach((url) => URL.revokeObjectURL(url));
    };
  }, [note, owner]);

  const span = useMemo(() => periodWindow(period, gate.asOf, from, to, weeks), [period, gate.asOf, from, to, weeks]);
  const shown = useMemo(() => weeks.filter((item) => overlaps(item, span.from, span.to)), [weeks, span]);
  const current = useMemo(() => weeks.find((item) => item.week_start === weekStart) || note, [weeks, weekStart, note]);
  const index = shown.findIndex((item) => item.week_start === weekStart);

  function choosePeriod(next: WeekPeriod) {
    localStorage.setItem(PERIOD_KEY, next);
    setPeriod(next);
  }

  function chooseFrom(next: string) {
    localStorage.setItem(FROM_KEY, next);
    setFrom(next);
  }

  function chooseTo(next: string) {
    localStorage.setItem(TO_KEY, next);
    setTo(next);
  }

  async function save() {
    if (!weekStart) return;
    setSaving(true);
    try {
      const data = await api<WeekNote>(`/api/weekly/${weekStart}`, {
        method: "PUT",
        body: JSON.stringify({ body, owner_id: owner }),
      });
      setNote(data);
      setBody(data.body);
      await loadList();
      gate.report("");
    } catch (error) {
      gate.report(error);
    } finally {
      setSaving(false);
    }
  }

  async function addFiles(files: FileList | File[]) {
    if (!weekStart) return;
    const list = [...files].filter((file) => file.type.startsWith("image/"));
    if (!list.length) {
      gate.report(new Error("请选择图片"));
      return;
    }
    setSaving(true);
    try {
      let data = note;
      for (const file of list) {
        if (file.size > 4 * 1024 * 1024) throw new Error("单张图片不能超过 4MB");
        data = await api<WeekNote>(`/api/weekly/${weekStart}/images`, {
          method: "POST",
          body: JSON.stringify({
            filename: file.name,
            mime: file.type,
            data: await readFile(file),
            owner_id: owner,
          }),
        });
      }
      if (data) setNote(data);
      await loadList();
      gate.report("");
    } catch (error) {
      gate.report(error);
    } finally {
      setSaving(false);
    }
  }

  async function removeImage(id: number) {
    setSaving(true);
    try {
      const suffix = owner ? `?owner_id=${encodeURIComponent(owner)}` : "";
      const data = await api<WeekNote>(`/api/weekly/images/${id}${suffix}`, { method: "DELETE" });
      setNote(data);
      await loadList();
      gate.report("");
    } catch (error) {
      gate.report(error);
    } finally {
      setSaving(false);
    }
  }

  async function clearWeek() {
    if (!weekStart || !window.confirm("撤回这一周的结论和图片？")) return;
    setSaving(true);
    try {
      const suffix = owner ? `?owner_id=${encodeURIComponent(owner)}` : "";
      const data = await api<WeekNote>(`/api/weekly/${weekStart}${suffix}`, { method: "DELETE" });
      setNote(data);
      setBody("");
      await loadList();
      gate.report("");
    } catch (error) {
      gate.report(error);
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="weekly">
      <section className="card">
        <div className="top">
          <h2>交易周</h2>
          {gate.admin ? (
            <label className="asof">账本
              <select value={owner} onChange={(event) => setOwner(event.target.value)}>
                <option value="">我的</option>
                {people.filter((item) => item.username).map((item) => (
                  <option key={item.id} value={item.id}>{item.username}</option>
                ))}
              </select>
            </label>
          ) : null}
        </div>
        <p className="hint">一周按沪深交易日来算，从这周第一个交易日到最后一个交易日。结论由人来写，可以配图。文字和图片都记在这本账里，备份时一起带走。</p>
        <div className="filters">
          <label>显示周期
            <select value={period} onChange={(event) => choosePeriod(event.target.value as WeekPeriod)}>
              <option value="all">全部</option>
              <option value="4">近4周</option>
              <option value="12">近12周</option>
              <option value="26">近26周</option>
              <option value="year">今年</option>
              <option value="custom">自定义</option>
            </select>
          </label>
          {period === "custom" ? (
            <>
              <label>从<input type="date" value={from} onChange={(event) => chooseFrom(event.target.value)} /></label>
              <label>到<input type="date" value={to} onChange={(event) => chooseTo(event.target.value)} /></label>
            </>
          ) : null}
        </div>
        <p className="hint">显示周期按交易周和这段时间是否重叠。近几周从当前日期所在的交易周往回数。上面的日期会跳到对应的交易周。</p>
        <div className="week-list">
          {shown.length ? shown.map((item) => (
            <button
              key={item.week_start}
              type="button"
              className={`week-item ${item.week_start === weekStart ? "active" : ""}`}
              onClick={() => loadWeek(item.week_start).catch((error) => gate.report(error))}
            >
              <strong>{weekLabel(item)}</strong>
              <span>{item.filled ? (item.preview || `${item.image_count} 张图`) : "还没写"}</span>
            </button>
          )) : <p className="hint">这段时间里没有交易周。</p>}
        </div>
      </section>
      <section className="card stack">
        <div className="top">
          <h2>{current ? weekLabel(current) : "本周结论"}</h2>
          <div className="row">
            <button className="btn secondary" type="button" disabled={index < 0 || index >= shown.length - 1} onClick={() => loadWeek(shown[index + 1].week_start).catch((error) => gate.report(error))}>上一周</button>
            <button className="btn secondary" type="button" disabled={index <= 0} onClick={() => loadWeek(shown[index - 1].week_start).catch((error) => gate.report(error))}>下一周</button>
          </div>
        </div>
        <p className="hint">{note?.updated_at ? `上次保存 ${note.updated_at.replace("T", " ").slice(0, 16)}` : "这一周还没有结论。"}</p>
        <label>结论
          <textarea
            rows={10}
            value={body}
            placeholder="写下这一周的判断、操作和接下来要注意的事"
            onChange={(event) => setBody(event.target.value)}
            onPaste={(event) => {
              const files = [...event.clipboardData.files];
              if (files.length) {
                event.preventDefault();
                addFiles(files);
              }
            }}
          />
        </label>
        <div
          className="drop"
          onDragOver={(event) => event.preventDefault()}
          onDrop={(event) => {
            event.preventDefault();
            addFiles(event.dataTransfer.files);
          }}
        >
          <label className="btn secondary">
            加上图片
            <input
              type="file"
              accept="image/jpeg,image/png,image/webp,image/gif"
              multiple
              hidden
              onChange={(event) => {
                if (event.target.files) addFiles(event.target.files);
                event.target.value = "";
              }}
            />
          </label>
          <span className="hint">可以点选、拖进来，或在结论框里粘贴。一周最多 8 张，单张不超过 4MB。</span>
        </div>
        {note?.images.length ? (
          <div className="shots">
            {note.images.map((image) => (
              <figure key={image.id}>
                {urls[image.id] ? <img src={urls[image.id]} alt={image.filename} /> : <div className="hint">正在读取图片…</div>}
                <figcaption>
                  <span>{image.filename}</span>
                  <button className="btn secondary" type="button" disabled={saving} onClick={() => removeImage(image.id)}>去掉</button>
                </figcaption>
              </figure>
            ))}
          </div>
        ) : null}
        <div className="row">
          <button className="btn" type="button" disabled={saving} onClick={save}>保存结论</button>
          <button className="btn secondary" type="button" disabled={saving || !(note?.body || note?.images.length)} onClick={clearWeek}>撤回本周</button>
        </div>
      </section>
    </div>
  );
}
