const DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"];
const LABELS = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"];
const esc = (value) => String(value).replace(/[&<>"']/g, (char) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"})[char]);
const minute = (at) => Number(at.slice(0, 2)) * 60 + Number(at.slice(3, 5));
const time = (value) => `${String(Math.floor(value / 60)).padStart(2, "0")}:${String(value % 60).padStart(2, "0")}`;
const clone = (value) => JSON.parse(JSON.stringify(value));

function normalized(rows) {
  return rows.sort((a, b) => minute(a.at) - minute(b.at)).filter((row, index, list) => index === 0 || row.temperature !== list[index - 1].temperature);
}

function insertInterval(rows, start, end, temperature) {
  const at = (point) => [...rows].reverse().find((row) => minute(row.at) <= point).temperature;
  const after = end < 1440 ? at(end) : null;
  const changed = rows.filter((row) => minute(row.at) < start || minute(row.at) >= end);
  const atStart = changed.findIndex((row) => minute(row.at) === start);
  if (atStart >= 0) changed.splice(atStart, 1);
  changed.push({at: time(start), temperature});
  if (end < 1440 && !changed.some((row) => minute(row.at) === end)) changed.push({at: time(end), temperature: after});
  return normalized(changed);
}

class TrvSchedulePanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({mode: "open"});
    this.rooms = [];
    this.roomName = "";
    this.selected = new Set();
    this.days = new Set(DAYS);
    this.temperature = 20;
    this.start = "09:00";
    this.end = "11:00";
    this.dirty = false;
    this.busy = false;
    this.error = "";
    this.message = "";
    this.shadowRoot.addEventListener("click", (event) => this.onClick(event));
    this.shadowRoot.addEventListener("change", (event) => this.onChange(event));
  }

  set hass(value) {
    this._hass = value;
    if (value && !this.loaded && !this.busy) this.load();
  }
  get hass() { return this._hass; }
  connectedCallback() { this.render(); if (this.hass && !this.loaded) this.load(); }
  get room() { return this.rooms.find((room) => room.name === this.roomName); }

  async load() {
    this.busy = true; this.render();
    try {
      const data = await this.hass.callWS({type: "trv_schedule/get_schedules"});
      this.rooms = data.rooms;
      this.dryRun = data.dry_run;
      if (!this.roomName || !this.room) this.roomName = this.rooms[0]?.name || "";
      this.loaded = true;
      this.error = "";
    } catch (error) { this.error = error.message || String(error); }
    finally { this.busy = false; this.render(); }
  }

  onChange(event) {
    const target = event.target;
    if (target.id === "room") {
      if (this.busy) { target.value = this.roomName; return; }
      if (this.dirty && !window.confirm("Ungespeicherte Änderungen verwerfen?")) { this.render(); return; }
      this.roomName = target.value; this.selected.clear(); this.dirty = false; this.error = ""; this.message = "";
      this.render();
    } else if (target.id === "temperature") this.temperature = Number(target.value);
    else if (target.id === "start") this.start = target.value;
    else if (target.id === "end") this.end = target.value;
    else if (target.dataset.day) {
      if (target.checked) this.days.add(target.dataset.day); else this.days.delete(target.dataset.day);
    }
  }

  async onClick(event) {
    const button = event.target.closest("button");
    if (!button || this.busy) return;
    if (button.dataset.slot) {
      const key = button.dataset.slot;
      if (this.selected.has(key)) this.selected.delete(key); else this.selected.add(key);
      this.render(); return;
    }
    if (button.dataset.action === "clear") { this.selected.clear(); this.render(); return; }
    if (button.dataset.action === "apply") {
      if (!this.selected.size) return;
      for (const key of this.selected) {
        const [day, index] = key.split(":");
        const row = this.room.week[day][Number(index)];
        if (row) row.temperature = this.temperature;
      }
      for (const day of DAYS) this.room.week[day] = normalized(this.room.week[day]);
      this.selected.clear(); this.dirty = true; this.message = "Noch nicht gespeichert"; this.render(); return;
    }
    if (button.dataset.action === "add") {
      const start = minute(this.start), end = minute(this.end);
      if (!this.days.size || !Number.isFinite(start) || !Number.isFinite(end) || start >= end) {
        this.error = "Bitte Tage und ein gültiges Zeitfenster auswählen."; this.render(); return;
      }
      for (const day of this.days) this.room.week[day] = insertInterval(this.room.week[day], start, end, this.temperature);
      this.selected.clear(); this.dirty = true; this.error = ""; this.message = "Noch nicht gespeichert"; this.render(); return;
    }
    if (button.dataset.action === "save") await this.save(false);
    if (button.dataset.action === "reset") {
      if (window.confirm("Diesen Raum auf den Zeitplan aus configuration.yaml zurücksetzen?")) await this.save(true);
    }
  }

  async save(reset) {
    this.busy = true; this.error = ""; this.message = ""; this.render();
    try {
      const payload = {type: "trv_schedule/set_schedule", name: this.roomName, revision: this.room.revision};
      if (!reset) {
        payload.week = clone(this.room.week);
        const preview = await this.hass.callWS({...payload, preview: true});
        const adjusted = DAYS.filter(day => {
          const before = payload.week[day], after = preview.week[day];
          return before.length !== after.length || before.some((row, i) =>
            row.at !== after[i].at || row.temperature !== after[i].temperature);
        });
        if (adjusted.length) {
          const labels = adjusted.map(day => LABELS[DAYS.indexOf(day)]).join(", ");
          this.room.week = preview.week;
          this.selected.clear();
          this.message = `Heizzeiten auf mindestens eine Stunde verlängert (${labels}). Bitte prüfen und erneut speichern.`;
          return;
        }
      }
      const data = await this.hass.callWS(payload);
      this.rooms = data.rooms; this.dirty = false;
      this.message = reset ? "YAML-Zeitplan wiederhergestellt" : this.dryRun ? "Zeitplan gespeichert · Ventilbefehle nur protokolliert" : "Zeitplan gespeichert und an das Ventil gesendet";
    } catch (error) { this.error = error.message || String(error); }
    finally { this.busy = false; this.render(); }
  }

  render() {
    const room = this.room;
    const options = Array.from({length: 49}, (_, index) => time(index * 30));
    const selectTime = (id, value) => `<select id="${id}">${options.filter((item) => id === "end" || item !== "24:00").map((item) => `<option value="${item}" ${item === value ? "selected" : ""}>${item}</option>`).join("")}</select>`;
    this.shadowRoot.innerHTML = `
      <style>
        :host { display:block; min-height:100vh; box-sizing:border-box; background:var(--primary-background-color,#f5f6f7); color:var(--primary-text-color,#20252b); font:14px/1.45 system-ui,sans-serif; }
        * { box-sizing:border-box; } button,select,input { font:inherit; }
        main { max-width:1100px; margin:auto; padding:24px clamp(14px,3vw,32px) 60px; }
        header { display:flex; align-items:flex-start; justify-content:space-between; gap:20px; margin-bottom:22px; }
        h1 { margin:0; font-size:clamp(23px,3vw,32px); font-weight:700; letter-spacing:-.03em; }
        h2 { margin:0 0 14px; font-size:15px; letter-spacing:.01em; }
        p { margin:5px 0 0; color:var(--secondary-text-color,#66717c); }
        .eyebrow { color:var(--primary-color,#1479ad); font-size:11px; font-weight:800; letter-spacing:.12em; text-transform:uppercase; }
        .card { background:var(--card-background-color,#fff); border:1px solid var(--divider-color,#dce1e5); border-radius:18px; box-shadow:0 5px 22px #0000000a; padding:20px; margin-bottom:16px; }
        .toolbar,.actions,.fields,.daychecks { display:flex; gap:10px; align-items:center; flex-wrap:wrap; }
        .toolbar { justify-content:space-between; margin-bottom:20px; }
        label { color:var(--secondary-text-color,#66717c); font-size:12px; font-weight:600; }
        select { color:var(--primary-text-color,#20252b); background:var(--card-background-color,#fff); border:1px solid var(--divider-color,#ccd4d9); border-radius:10px; padding:8px 10px; min-height:38px; }
        #room { min-width:190px; font-size:15px; font-weight:650; }
        .badge { display:inline-flex; border-radius:999px; padding:5px 10px; background:color-mix(in srgb,var(--primary-color,#1479ad) 12%,transparent); color:var(--primary-color,#1479ad); font-size:11px; font-weight:700; }
        .badges { display:flex; gap:6px; flex-wrap:wrap; }
        .scale,.dayrow { display:grid; grid-template-columns:42px minmax(0,1fr); align-items:center; gap:10px; }
        .scale { color:var(--secondary-text-color,#66717c); font-size:10px; margin:4px 0 8px; }
        .hours { display:flex; justify-content:space-between; }
        .dayrow { margin:7px 0; }
        .daylabel { font-weight:700; }
        .track { height:47px; position:relative; border-radius:9px; overflow:hidden; background:var(--secondary-background-color,#edf0f2); background-image:linear-gradient(to right,transparent calc(25% - 1px),#00000012 25%,transparent calc(25% + 1px),transparent calc(50% - 1px),#00000012 50%,transparent calc(50% + 1px),transparent calc(75% - 1px),#00000012 75%,transparent calc(75% + 1px)); }
        .slot { position:absolute; top:3px; bottom:3px; border:0; border-right:2px solid var(--card-background-color,#fff); border-radius:7px; color:#fff; font-size:11px; font-weight:750; padding:3px 4px; cursor:pointer; display:flex; align-items:center; justify-content:center; text-align:center; overflow:hidden; white-space:nowrap; text-overflow:ellipsis; }
        .slot.cool { background:#467b99; } .slot.warm { background:#d17943; } .slot.hot { background:#bf5b5b; }
        .slot:hover { filter:brightness(1.09); } .slot.selected { outline:3px solid var(--primary-color,#1680bc); outline-offset:-3px; box-shadow:inset 0 0 0 2px #fff; z-index:1; }
        .hint { margin-top:14px; font-size:12px; }
        .editgrid { display:grid; grid-template-columns:1fr 1fr; gap:18px; }
        .editgrid .card { margin:0; }
        .fields { margin:12px 0; } .field { display:flex; flex-direction:column; gap:5px; }
        .daychecks { margin:12px 0 16px; gap:7px; }
        .daychecks label { padding:7px 9px; border:1px solid var(--divider-color,#ccd4d9); border-radius:9px; cursor:pointer; color:var(--primary-text-color,#20252b); }
        .daychecks input { accent-color:var(--primary-color,#1479ad); margin:0 4px 0 0; }
        button.action { border:0; border-radius:10px; padding:9px 14px; min-height:38px; color:#fff; background:var(--primary-color,#1479ad); font-weight:700; cursor:pointer; }
        button.action:disabled { opacity:.45; cursor:default; } button.secondary { background:var(--secondary-background-color,#edf0f2); color:var(--primary-text-color,#20252b); }
        .footer { margin-top:17px; display:flex; justify-content:space-between; align-items:center; gap:12px; flex-wrap:wrap; }
        .notice { min-height:18px; font-size:12px; } .notice.error { color:var(--error-color,#b43737); } .notice.success { color:#338663; }
        @media(max-width:700px) { .editgrid { grid-template-columns:1fr; } .card { padding:14px; } .slot { font-size:9px; } .track { height:41px; } }
      </style>
      <main>
        <header><div><div class="eyebrow">TRV Schedule Controller</div><h1>Wochenplan</h1><p>Temperaturen direkt im Ventil planen</p></div><div class="badges">${this.dryRun ? '<span class="badge">Vorschau · dry run</span>' : ''}<span class="badge">Mo–So</span></div></header>
        ${room ? `<section class="card">
          <div class="toolbar"><div><label for="room">Raum</label><br><select id="room">${this.rooms.map((item) => `<option value="${esc(item.name)}" ${item.name === this.roomName ? "selected" : ""}>${esc(item.label)}</option>`).join("")}</select></div><span class="badge">${room.source === "yaml" ? "Aus YAML" : "Im Editor gespeichert"}</span></div>
          <div class="scale"><span></span><div class="hours"><span>00</span><span>06</span><span>12</span><span>18</span><span>24</span></div></div>
          ${DAYS.map((day, dayIndex) => `<div class="dayrow"><span class="daylabel">${LABELS[dayIndex]}</span><div class="track">${room.week[day].map((row, index, list) => {
            const start = minute(row.at), end = index + 1 < list.length ? minute(list[index + 1].at) : 1440;
            const key = `${day}:${index}`;
            const tone = row.temperature >= 21 ? "hot" : row.temperature >= 19 ? "warm" : "cool";
            return `<button type="button" class="slot ${tone} ${this.selected.has(key) ? "selected" : ""}" data-slot="${key}" style="left:${start / 14.4}%;width:${(end - start) / 14.4}%" title="${LABELS[dayIndex]} ${row.at}–${end === 1440 ? "24:00" : time(end)} · ${row.temperature} °C" aria-pressed="${this.selected.has(key)}">${row.temperature}°</button>`;
          }).join("")}</div></div>`).join("")}
          <p class="hint">Blöcke antippen, um mehrere auszuwählen. Die Uhrzeiten bleiben dabei erhalten.</p>
        </section>
        <div class="editgrid"><section class="card"><h2>Ausgewählte Blöcke</h2><p>${this.selected.size} ausgewählt · Zieltemperatur ändern</p><div class="fields"><div class="field"><label for="temperature">Temperatur</label><select id="temperature">${Array.from({length:63}, (_, index) => 4 + index * .5).map((value) => `<option value="${value}" ${value === this.temperature ? "selected" : ""}>${value.toFixed(1)} °C</option>`).join("")}</select></div></div><div class="actions"><button class="action" data-action="apply" ${this.selected.size ? "" : "disabled"}>Temperatur zuweisen</button><button class="action secondary" data-action="clear" ${this.selected.size ? "" : "disabled"}>Auswahl löschen</button></div></section>
        <section class="card"><h2>Neuen Zeitraum setzen</h2><p>Nach einer Erhöhung gilt die höhere Zieltemperatur mindestens eine Stunde. Änderungen vor dem Speichern prüfen.</p><div class="daychecks">${DAYS.map((day, index) => `<label><input type="checkbox" data-day="${day}" ${this.days.has(day) ? "checked" : ""}>${LABELS[index]}</label>`).join("")}</div><div class="fields"><div class="field"><label for="start">Von</label>${selectTime("start", this.start)}</div><div class="field"><label for="end">Bis</label>${selectTime("end", this.end)}</div></div><button class="action secondary" data-action="add">Zeitraum hinzufügen</button></section></div>
        <section class="card footer"><div><div class="notice ${this.error ? "error" : "success"}" role="status">${esc(this.error || this.message || (this.dirty ? "Noch nicht gespeichert" : ""))}</div><p>Maximal 6 Schaltpunkte pro Tag · 4–35 °C · 0,5 °C Schritte</p></div><div class="actions"><button class="action secondary" data-action="reset" ${this.busy ? "disabled" : ""}>Auf YAML zurücksetzen</button><button class="action" data-action="save" ${this.busy || !this.dirty ? "disabled" : ""}>Zeitplan speichern</button></div></section>` : `<section class="card">${esc(this.error || (this.busy ? "Zeitpläne werden geladen …" : "Keine Räume konfiguriert"))}</section>`}
      </main>`;
  }
}
customElements.define("trv-schedule-panel", TrvSchedulePanel);
