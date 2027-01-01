// Exercise the real save handler with a simulated Home Assistant WebSocket.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const test = require("node:test");

let Panel;
vm.runInNewContext(fs.readFileSync("custom_components/trv_schedule/frontend/week-planner.js", "utf8"), {
  HTMLElement: class {},
  customElements: {define(name, component) { Panel = component; }},
});

function draft() {
  const days = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"];
  const week = Object.fromEntries(days.map(day => [day, [{at: "00:00", temperature: 16}]]));
  week.monday.push({at: "20:30", temperature: 20}, {at: "21:00", temperature: 16});
  const panel = Object.create(Panel.prototype);
  Object.assign(panel, {
    rooms: [{name: "Room", week, revision: "original"}], roomName: "Room", dirty: true,
    selected: new Set(["monday:1"]), render() {},
  });
  return panel;
}

test("review adjusted times before sending the write", async () => {
  const panel = draft();
  const writes = [];
  panel._hass = {async callWS(request) {
    if (request.preview) {
      const week = structuredClone(request.week);
      week.monday[2].at = "21:30";
      return {week};
    }
    writes.push(request);
    return {rooms: [{name: request.name, week: request.week}]};
  }};
  await panel.save(false);
  assert.equal(writes.length, 0);
  assert.equal(panel.room.week.monday[2].at, "21:30");
  assert.equal(panel.selected.size, 0);
  assert.equal(panel.dirty, true);
  assert.match(panel.message, /Mo.*erneut speichern/);
  await panel.save(false);
  assert.equal(writes.length, 1);
  assert.equal(writes[0].revision, "original");
  assert.equal(writes[0].week.monday[2].at, "21:30");
  assert.equal(panel.dirty, false);
});

test("stale saves and resets carry the original revision and preserve the draft", async () => {
  for (const reset of [false, true]) {
    const panel = draft();
    const writes = [];
    panel._hass = {async callWS(request) {
      if (request.preview) return {week: request.week};
      writes.push(request);
      throw new Error("Veralteter Wochenplan");
    }};
    await panel.save(reset);
    assert.equal(writes.length, 1);
    assert.equal(writes[0].revision, "original");
    assert.equal("week" in writes[0], !reset);
    assert.equal(panel.room.week.monday[2].at, "21:00");
    assert.equal(panel.error, "Veralteter Wochenplan");
    assert.equal(panel.dirty, true);
    assert.equal(panel.busy, false);
  }
});

test("a failed preview cannot reset or write a schedule", async () => {
  const panel = draft();
  const calls = [];
  panel._hass = {async callWS(request) {
    calls.push(request);
    throw new Error("Too many transitions");
  }};
  await panel.save(false);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].preview, true);
  assert.equal(panel.room.week.monday[2].at, "21:00");
  assert.equal(panel.error, "Too many transitions");
  assert.equal(panel.dirty, true);
  assert.equal(panel.busy, false);
});
