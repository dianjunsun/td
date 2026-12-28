import { useEffect, useMemo, useState } from "react";
import type { Gate } from "../App";
import { api, apiBlob } from "../api";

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

  const current = useMemo(() => weeks.find((item) => item.week_start === weekStart) || note, [weeks, weekStart, note]);
  const index = weeks.findIndex((item) => item.week_start === weekStart);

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
        <div className="week-list">
          {weeks.map((item) => (
            <button
              key={item.week_start}
              type="button"
              className={`week-item ${item.week_start === weekStart ? "active" : ""}`}
              onClick={() => loadWeek(item.week_start).catch((error) => gate.report(error))}
            >
              <strong>{weekLabel(item)}</strong>
              <span>{item.filled ? (item.preview || `${item.image_count} 张图`) : "还没写"}</span>
            </button>
          ))}
        </div>
      </section>
      <section className="card stack">
        <div className="top">
          <h2>{current ? weekLabel(current) : "本周结论"}</h2>
          <div className="row">
            <button className="btn secondary" type="button" disabled={index < 0 || index >= weeks.length - 1} onClick={() => loadWeek(weeks[index + 1].week_start).catch((error) => gate.report(error))}>上一周</button>
            <button className="btn secondary" type="button" disabled={index <= 0} onClick={() => loadWeek(weeks[index - 1].week_start).catch((error) => gate.report(error))}>下一周</button>
          </div>
        </div>
        <p className="hint">{note?.updated_at ? `上次保存 ${note.updated_at.replace("T", " ").slice(0, 16)}` : "这一周还没有结论。"} 上面的日期会跳到对应的交易周。</p>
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
