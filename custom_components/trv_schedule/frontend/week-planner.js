const DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday", "holiday"];
const LABELS = {monday: "Mo", tuesday: "Di", wednesday: "Mi", thursday: "Do", friday: "Fr", saturday: "Sa", sunday: "So", holiday: "Feiertage"};
const esc = (value) => String(value).replace(/[&<>"']/g, (char) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"})[char]);
const minute = (at) => Number(at.slice(0, 2)) * 60 + Number(at.slice(3, 5));
const time = (value) => `${String(Math.floor(value / 60)).padStart(2, "0")}:${String(value % 60).padStart(2, "0")}`;
const clone = (value) => JSON.parse(JSON.stringify(value));
const STEP = 15;
const REPO = "https://github.com/maxammann/ha-thermostats";

function controllerUpdate(states, knownId) {
  const matches = (entity) => {
    const url = entity?.attributes?.release_url;
    return typeof url === "string" && (url === REPO || url.startsWith(REPO + "/"));
  };
  // Match by repository even if the administrator renamed the update entity.
  if (knownId && matches(states[knownId])) return knownId;
  return Object.keys(states).find(id => id.startsWith("update.") && matches(states[id]));
}

function versionLabel(installed, plannerHash) {
  if (installed) {
    const hash = /^[a-f0-9]{7,40}$/i.test(installed);
    const version = hash ? installed.slice(0, 10) : installed;
    return hash
      ? `<a href="${REPO}/commit/${installed}" target="_blank" rel="noopener noreferrer">Installiert <code>${version}</code></a>`
      : `Installiert <code>${esc(version)}</code>`;
  }
  return plannerHash ? `UI <code>${esc(plannerHash)}</code>` : "";
}

// Each interior boundary is shared by the blocks on either side. Midnight
// stays fixed, and even minute-precise YAML blocks must remain reachable.
function limits(rows, index) {
  const previous = minute(rows[index - 1].at);
  const next = index + 1 < rows.length ? minute(rows[index + 1].at) : 1440;
  return {min: previous + 1, max: next - 1};
}

function dragMinute(start, dx, width, {min, max}) {
  const delta = dx * 1440 / width;
  if (Math.abs(delta) < STEP / 2) return start;
  const snapped = Math.round((start + delta) / STEP) * STEP;
  const first = Math.ceil(min / STEP) * STEP;
  const last = Math.floor(max / STEP) * STEP;
  // Don't jump away from an existing off-grid time when already at an edge.
  return Math.max(Math.min(start, first), Math.min(Math.max(start, last), snapped));
}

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
    this.drag = null;
    this.shadowRoot.addEventListener("click", (event) => this.onClick(event));
    this.shadowRoot.addEventListener("change", (event) => this.onChange(event));
    this.shadowRoot.addEventListener("pointerdown", (event) => this.startResize(event));
    this.shadowRoot.addEventListener("pointermove", (event) => this.moveResize(event));
    this.shadowRoot.addEventListener("pointerup", (event) => this.finishResize(event, true));
    for (const type of ["pointercancel", "lostpointercapture"]) {
      this.shadowRoot.addEventListener(type, (event) => this.finishResize(event, false));
    }
    this.shadowRoot.addEventListener("keydown", (event) => this.onKey(event));
  }

  set hass(value) {
    this._hass = value;
    this.updateVersion();
    if (value && !this.loaded && !this.busy) this.load();
  }
  get hass() { return this._hass; }
  set panel(value) {
    this.plannerHash = value?.config?.planner_hash;
    this.updateVersion();
  }

  updateVersion() {
    const states = this.hass?.states || {};
    this.updateId = controllerUpdate(states, this.updateId);
    const entity = states[this.updateId];
    const installed = entity && !["unknown", "unavailable"].includes(entity.state)
      ? entity.attributes.installed_version : null;
    if (installed) this.firstVersion ??= installed;
    const badge = this.shadowRoot.querySelector("#version");
    if (!badge) return;
    const label = versionLabel(installed, this.plannerHash);
    const changed = installed && this.firstVersion !== installed;
    const html = label + (changed ? " · Seite neu laden" : "");
    // State updates arrive during edits and drags. Only touch the badge.
    if (badge.innerHTML !== html) badge.innerHTML = html;
    badge.hidden = !label;
    badge.title = this.plannerHash ? `Wochenplan UI · SHA-256 ${this.plannerHash}` : "";
  }
  connectedCallback() { this.render(); if (this.hass && !this.loaded && !this.busy) this.load(); }
  disconnectedCallback() { this.drag = null; }
  get room() { return this.rooms.find((room) => room.name === this.roomName); }
  // A seven-day backend must never receive a fabricated eighth row.
  get planDays() { return DAYS.filter(day => day in this.room.week); }

  setSchedules(data) {
    this.rooms = data.rooms;
    this.savedRooms = clone(data.rooms);
    this.dryRun = data.dry_run;
    const date = data.holiday_date?.split("-").reverse().join(".");
    const holiday = data.holiday_active ? data.holiday_name || "Feiertag" : "Kein Feiertag";
    this.holidayInfo = data.holiday_source ? [data.holiday_source, date, holiday].filter(Boolean).join(" · ") : "";
    this.selected.clear();
    this.dirty = false;
  }

  async load() {
    this.busy = true; this.render();
    try {
      const data = await this.hass.callWS({type: "trv_schedule/get_schedules"});
      this.setSchedules(data);
      if (!this.roomName || !this.room) this.roomName = this.rooms[0]?.name || "";
      this.loaded = true;
      this.error = "";
    } catch (error) { this.error = error.message || String(error); }
    finally { this.busy = false; this.render(); }
  }

  onChange(event) {
    const target = event.target;
    if (target.id === "room") {
      if (this.dirty && !window.confirm("Ungespeicherte Änderungen verwerfen?")) { this.render(); return; }
      if (this.dirty) this.rooms = clone(this.savedRooms);
      this.roomName = target.value; this.selected.clear(); this.dirty = false; this.error = ""; this.message = "";
      this.render();
    } else if (target.id === "temperature") this.temperature = Number(target.value);
    else if (target.id === "start") this.start = target.value;
    else if (target.id === "end") this.end = target.value;
    else if (target.dataset.day) {
      if (target.checked) this.days.add(target.dataset.day); else this.days.delete(target.dataset.day);
    }
  }

  startResize(event) {
    const handle = event.target.closest("[data-boundary]");
    if (!handle || this.busy || this.drag || !event.isPrimary || event.button !== 0) return;
    const [day, position] = handle.dataset.boundary.split(":");
    const index = Number(position);
    const rows = this.room.week[day];
    const track = handle.closest(".track");
    const width = track.getBoundingClientRect().width;
    if (!width) return;
    event.preventDefault();
    handle.focus({preventScroll: true});
    handle.setPointerCapture(event.pointerId);
    const start = minute(rows[index].at);
    this.drag = {handle, track, rows, index, start, value: start, width,
      x: event.clientX, id: event.pointerId, bounds: limits(rows, index)};
    handle.classList.add("dragging");
  }

  moveResize(event) {
    const drag = this.drag;
    if (!drag || drag.id !== event.pointerId) return;
    const {handle, track, rows, index, start, x, width, bounds} = drag;
    const value = dragMinute(start, event.clientX - x, width, bounds);
    if (value === drag.value) return;
    drag.value = value;
    const slots = track.querySelectorAll(".slot");
    slots[index - 1].style.width = `${(value - minute(rows[index - 1].at)) / 14.4}%`;
    slots[index].style.left = handle.style.left = `${value / 14.4}%`;
    slots[index].style.width = `${(bounds.max + 1 - value) / 14.4}%`;
    handle.setAttribute("aria-valuenow", value);
    handle.setAttribute("aria-valuetext", time(value));
    handle.querySelector(".bubble").textContent = time(value);
  }

  finishResize(event, commit) {
    if (!this.drag || this.drag.id !== event.pointerId) return;
    if (commit) this.moveResize(event);
    const {handle, value} = this.drag;
    this.drag = null;
    this.setBoundary(handle, commit ? value : null);
  }

  onKey(event) {
    if (event.key === "Escape" && this.drag) {
      event.preventDefault();
      this.finishResize({pointerId: this.drag.id}, false);
      return;
    }
    const handle = event.target.closest("[data-boundary]");
    if (!handle || this.drag || this.busy) return;
    const step = event.shiftKey ? 1 : STEP;
    const current = Number(handle.getAttribute("aria-valuenow"));
    const next = {ArrowLeft: current - step, ArrowRight: current + step,
      ArrowDown: current - step, ArrowUp: current + step,
      Home: Number(handle.getAttribute("aria-valuemin")),
      End: Number(handle.getAttribute("aria-valuemax"))}[event.key];
    if (typeof next !== "number") return;
    event.preventDefault();
    this.setBoundary(handle, next);
  }

  setBoundary(handle, value) {
    const key = handle.dataset.boundary;
    const [day, position] = key.split(":");
    const rows = this.room.week[day];
    const {min, max} = limits(rows, Number(position));
    if (value !== null) {
      const at = time(Math.max(min, Math.min(max, value)));
      if (at !== rows[position].at) {
        rows[position].at = at;
        this.dirty = true;
        this.error = "";
        this.message = "Noch nicht gespeichert";
      }
    }
    this.render();
    this.shadowRoot.querySelector(`[data-boundary="${key}"]`).focus({preventScroll: true});
  }

  async onClick(event) {
    const button = event.target.closest("button");
    if (!button || this.busy || this.drag) return;
    if (button.dataset.action === "menu") {
      this.dispatchEvent(new CustomEvent("hass-toggle-menu", {bubbles: true, composed: true}));
      return;
    }
    if (button.dataset.slot) {
      const key = button.dataset.slot;
      if (this.selected.has(key)) this.selected.delete(key); else this.selected.add(key);
      this.render(); return;
    }
    if (button.dataset.action === "clear") { this.selected.clear(); this.render(); return; }
    if (button.dataset.action === "apply") {
      if (!this.selected.size) return;
      const changed = new Set();
      for (const key of this.selected) {
        const [day, index] = key.split(":");
        const row = this.room.week[day][Number(index)];
        if (row) { row.temperature = this.temperature; changed.add(day); }
      }
      for (const day of changed) this.room.week[day] = normalized(this.room.week[day]);
      this.selected.clear(); this.dirty = true; this.error = ""; this.message = "Noch nicht gespeichert"; this.render(); return;
    }
    if (button.dataset.action === "add") {
      const start = minute(this.start), end = minute(this.end);
      const days = this.planDays.filter(day => this.days.has(day));
      if (!days.length || !Number.isFinite(start) || !Number.isFinite(end) || start >= end) {
        this.error = "Bitte Tage und ein gültiges Zeitfenster auswählen."; this.render(); return;
      }
      for (const day of days) this.room.week[day] = insertInterval(this.room.week[day], start, end, this.temperature);
      this.selected.clear(); this.dirty = true; this.error = ""; this.message = "Noch nicht gespeichert"; this.render(); return;
    }
    if (button.dataset.action === "save") await this.save(false);
    if (button.dataset.action === "reset") {
      if (window.confirm("Diesen Raum auf den Zeitplan aus configuration.yaml zurücksetzen?")) await this.save(true);
    }
  }

  async save(reset) {
    if (!reset) {
      const tooLong = this.planDays.find(day => this.room.week[day].length > 6);
      if (tooLong) {
        this.error = `${LABELS[tooLong]} · Maximal 6 Schaltpunkte pro Tag. Bitte Blöcke zusammenfassen.`;
        this.render(); return;
      }
    }
    this.busy = true; this.error = ""; this.message = ""; this.render();
    try {
      const payload = {type: "trv_schedule/set_schedule", name: this.roomName};
      if (!reset) payload.week = clone(this.room.week);
      const data = await this.hass.callWS(payload);
      this.setSchedules(data);
      this.message = reset ? "YAML-Zeitplan wiederhergestellt" : this.dryRun ? "Zeitplan gespeichert · Ventilbefehle nur protokolliert" : "Zeitplan gespeichert und an das Ventil gesendet";
    } catch (error) { this.error = error.message || String(error); }
    finally { this.busy = false; this.render(); }
  }

  renderDay(day) {
    const room = this.room;
    const heading = day === "holiday" ? '<span class="long">Feiertage</span><span class="short">FT</span>' : LABELS[day];
    return `<div class="dayrow"><span class="daylabel" title="${LABELS[day]}">${heading}</span><div class="track">${room.week[day].map((row, index, list) => {
      const start = minute(row.at), end = index + 1 < list.length ? minute(list[index + 1].at) : 1440;
      const key = `${day}:${index}`;
      const tone = row.temperature >= 21 ? "hot" : row.temperature >= 19 ? "warm" : "cool";
      const label = `${LABELS[day]} ${row.at}–${time(end)} · ${row.temperature} °C`;
      const bounds = index && limits(list, index);
      const handle = index ? `<span class="boundary" data-boundary="${key}" role="slider" tabindex="0"
        style="left:${start / 14.4}%" aria-label="${LABELS[day]} Wechsel von ${list[index - 1].temperature} auf ${row.temperature} °C"
        aria-valuemin="${bounds.min}" aria-valuemax="${bounds.max}" aria-valuenow="${start}" aria-valuetext="${row.at}">
        <span class="bubble" aria-hidden="true">${row.at}</span></span>` : "";
      return `${handle}<button type="button" class="slot ${tone} ${this.selected.has(key) ? "selected" : ""}" data-slot="${key}" style="left:${start / 14.4}%;width:${(end - start) / 14.4}%" title="${label}" aria-label="${label}" aria-pressed="${this.selected.has(key)}">${row.temperature}°</button>`;
    }).join("")}</div></div>`;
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
        #version { gap:5px; font-variant-numeric:tabular-nums; }
        #version[hidden] { display:none; }
        #version a { color:inherit; text-decoration:none; }
        #version a:hover { text-decoration:underline; }
        #version code { font-size:12px; }
        .scale,.dayrow { display:grid; grid-template-columns:68px minmax(0,1fr); align-items:center; gap:10px; }
        .scale { color:var(--secondary-text-color,#66717c); font-size:10px; margin:4px 0 8px; }
        .hours { display:flex; justify-content:space-between; }
        .dayrow { margin:7px 0; }
        .daylabel { font-weight:700; }
        .daylabel .short { display:none; }
        .holiday-info { margin:6px 0 0; overflow-wrap:anywhere; }
        .track { height:50px; position:relative; border-radius:9px; background:var(--secondary-background-color,#edf0f2); }
        .boundary { position:absolute; top:0; width:24px; height:30px; transform:translateX(-50%); display:grid; place-items:center; z-index:2; cursor:ew-resize; touch-action:none; user-select:none; outline:none; }
        .boundary::before { content:""; width:6px; height:16px; border-radius:5px; background:var(--card-background-color,#fff); border:1px solid #253e5266; box-shadow:0 1px 3px #0002; }
        .boundary:is(:hover,:focus-visible,.dragging)::before { background:var(--primary-color,#1479ad); outline:2px solid var(--card-background-color,#fff); }
        .bubble { display:none; position:absolute; bottom:100%; min-width:54px; text-align:center; border-radius:7px; padding:4px 7px; background:var(--primary-text-color,#20252b); color:var(--card-background-color,#fff); font-weight:700; font-variant-numeric:tabular-nums; pointer-events:none; }
        .boundary:is(:hover,:focus-visible,.dragging) { z-index:3; }
        .boundary:is(:hover,:focus-visible,.dragging) .bubble { display:block; }
        .menu { background:none; border:none; font-size:23px; color:inherit; cursor:pointer; padding:3px 8px; }
        .title { display:flex; align-items:center; gap:10px; }
        .slot { position:absolute; top:3px; bottom:3px; border:0; border-right:2px solid var(--card-background-color,#fff); border-radius:7px; color:#fff; font-size:11px; font-weight:750; padding:3px 4px; cursor:pointer; display:flex; align-items:center; justify-content:center; text-align:center; overflow:hidden; white-space:nowrap; text-overflow:ellipsis; }
        .slot.cool { background:#467b99; } .slot.warm { background:#d17943; } .slot.hot { background:#bf5b5b; }
        .slot:hover { filter:brightness(1.09); } .slot.selected { outline:3px solid var(--primary-color,#1680bc); outline-offset:-3px; box-shadow:inset 0 0 0 2px #fff; z-index:1; }
        .hint { margin-top:14px; font-size:12px; }
        .editgrid { display:grid; grid-template-columns:1fr 1fr; gap:18px; }
        .editgrid .card { margin:0; }
        .fields { margin:12px 0; } .field { display:flex; flex-direction:column; gap:5px; }
        .daychecks { margin:12px 0 16px; gap:7px; }
        .daychecks:has([data-day="holiday"]) { display:grid; grid-template-columns:repeat(3,1fr) minmax(max-content,1fr); }
        .daychecks label { padding:7px 5px; text-align:center; white-space:nowrap; border:1px solid var(--divider-color,#ccd4d9); border-radius:9px; cursor:pointer; color:var(--primary-text-color,#20252b); }
        .daychecks input { accent-color:var(--primary-color,#1479ad); margin:0 4px 0 0; }
        button.action { border:0; border-radius:10px; padding:9px 14px; min-height:38px; color:#fff; background:var(--primary-color,#1479ad); font-weight:700; cursor:pointer; }
        button.action:disabled { opacity:.45; cursor:default; } button.secondary { background:var(--secondary-background-color,#edf0f2); color:var(--primary-text-color,#20252b); }
        .footer { margin-top:17px; display:flex; justify-content:space-between; align-items:center; gap:12px; flex-wrap:wrap; }
        .notice { min-height:18px; font-size:12px; } .notice.error { color:var(--error-color,#b43737); } .notice.success { color:#338663; }
        @media(max-width:700px) { .daylabel .long { display:none; } .daylabel .short { display:inline; } .editgrid { grid-template-columns:1fr; } .card { padding:14px; } .slot { font-size:10px; padding:1px; } .scale,.dayrow { grid-template-columns:24px minmax(0,1fr); gap:5px; } header { flex-wrap:wrap; gap:8px; } }
      </style>
      <main>
        <header><div class="title"><button type="button" class="menu" data-action="menu" aria-label="Seitenleiste umschalten">☰</button><div><div class="eyebrow">TRV Schedule Controller</div><h1>Wochenplan</h1><p>Temperaturen direkt im Ventil planen</p></div></div><div class="badges">${this.dryRun ? '<span class="badge">Vorschau · dry run</span>' : ''}<span class="badge" id="version" hidden></span></div></header>
        ${room ? `<section class="card">
          <div class="toolbar"><div><label for="room">Raum</label><br><select id="room">${this.rooms.map((item) => `<option value="${esc(item.name)}" ${item.name === this.roomName ? "selected" : ""}>${esc(item.label)}</option>`).join("")}</select></div><span class="badge">${room.source === "yaml" ? "Aus YAML" : "Im Editor gespeichert"}</span></div>
          <div class="scale"><span></span><div class="hours"><span>00</span><span>06</span><span>12</span><span>18</span><span>24</span></div></div>
          ${this.planDays.map(day => this.renderDay(day)).join("")}
          ${this.holidayInfo ? `<span class="badge holiday-info">Feiertage · ${esc(this.holidayInfo)}</span>` : ""}
          <p class="hint">Grenzen ziehen, um die Uhrzeit zu ändern. Pfeiltasten verschieben um 15 Minuten, mit Umschalt um eine Minute. Blöcke antippen, um mehrere auszuwählen.</p>
        </section>
        <div class="editgrid"><section class="card"><h2>Ausgewählte Blöcke</h2><p>${this.selected.size} ausgewählt · Zieltemperatur ändern</p><div class="fields"><div class="field"><label for="temperature">Temperatur</label><select id="temperature">${Array.from({length:63}, (_, index) => 4 + index * .5).map((value) => `<option value="${value}" ${value === this.temperature ? "selected" : ""}>${value.toFixed(1)} °C</option>`).join("")}</select></div></div><div class="actions"><button class="action" data-action="apply" ${this.selected.size ? "" : "disabled"}>Temperatur zuweisen</button><button class="action secondary" data-action="clear" ${this.selected.size ? "" : "disabled"}>Auswahl löschen</button></div></section>
        <section class="card"><h2>Neuen Zeitraum setzen</h2><p>Für ausgewählte Tage, mit Rückkehr zum vorigen Plan am Ende</p><div class="daychecks">${this.planDays.map(day => `<label><input type="checkbox" data-day="${day}" ${this.days.has(day) ? "checked" : ""}>${LABELS[day]}</label>`).join("")}</div><div class="fields"><div class="field"><label for="start">Von</label>${selectTime("start", this.start)}</div><div class="field"><label for="end">Bis</label>${selectTime("end", this.end)}</div></div><button class="action secondary" data-action="add">Zeitraum hinzufügen</button></section></div>
        <section class="card footer"><div><div class="notice ${this.error ? "error" : "success"}" role="status">${esc(this.error || this.message || (this.dirty ? "Noch nicht gespeichert" : ""))}</div><p>Maximal 6 Schaltpunkte pro Tag · 4–35 °C · 0,5 °C Schritte</p></div><div class="actions"><button class="action secondary" data-action="reset" ${this.busy ? "disabled" : ""}>Auf YAML zurücksetzen</button><button class="action" data-action="save" ${this.busy || !this.dirty ? "disabled" : ""}>Zeitplan speichern</button></div></section>` : `<section class="card">${esc(this.error || (this.busy ? "Zeitpläne werden geladen …" : "Keine Räume konfiguriert"))}</section>`}
      </main>`;
    this.updateVersion();
  }
}
if (!customElements.get?.("trv-schedule-panel")) {
  customElements.define("trv-schedule-panel", TrvSchedulePanel);
}
