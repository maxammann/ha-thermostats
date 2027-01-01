const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const source = fs.readFileSync("custom_components/trv_schedule/frontend/week-planner.js", "utf8");
const context = vm.createContext({HTMLElement: class {}, customElements: {define() {}}});
vm.runInContext(source, context);
const insert = (rows, start, end, temperature) => JSON.parse(JSON.stringify(
  vm.runInContext(`insertInterval(${JSON.stringify(rows)}, ${start}, ${end}, ${temperature})`, context)
));

const base = [
  {at: "00:00", temperature: 16},
  {at: "08:15", temperature: 20},
  {at: "11:30", temperature: 16},
];
assert.deepEqual(insert(base, 540, 660, 21), [
  ...base.slice(0, 2),
  {at: "09:00", temperature: 21},
  {at: "11:00", temperature: 20},
  base[2],
]);
assert.deepEqual(insert(base, 0, 1440, 18), [{at: "00:00", temperature: 18}]);
assert.deepEqual(insert(base, 480, 720, 19), [
  base[0],
  {at: "08:00", temperature: 19},
  {at: "12:00", temperature: 16},
]);
console.log("week planner interval tests passed");

const {limits, dragMinute} = context;
const morning = limits(base, 1);
const evening = limits(base, 2);
// At 720 px per day, 30 px is one hour. The grab offset should not matter.
assert.equal(dragMinute(495, -30, 720, morning), 435);
assert.equal(dragMinute(495, 30, 720, morning), 555);
assert.equal(dragMinute(690, -15, 720, evening), 660);
assert.equal(dragMinute(495, 999, 720, morning), 675);
assert.equal(dragMinute(495, -999, 720, morning), 15);
assert.equal(dragMinute(690, 999, 720, evening), 1425);
assert.equal(dragMinute(690, -999, 720, evening), 510);
// No movement or no free grid point must leave off-grid YAML times intact.
assert.equal(dragMinute(497, 1, 720, morning), 497);
const narrow = {min: 494, max: 494};
assert.equal(dragMinute(494, 200, 720, narrow), 494);
assert.equal(dragMinute(494, -200, 720, narrow), 494);
console.log("week planner resize tests passed");

const {controllerUpdate, versionLabel} = context;
const repo = "https://github.com/maxammann/ha-thermostats";
const states = {
  "update.other": {attributes: {release_url: repo + "-fork"}},
  "update.custom_name": {attributes: {release_url: repo, installed_version: "abc1234", latest_version: "def1234"}},
};
const entity = controllerUpdate(states);
assert.equal(entity, "update.custom_name");
assert.match(versionLabel(states[entity].attributes.installed_version), /commit\/abc1234"/);
assert.equal(controllerUpdate({}, entity), undefined);
assert.equal(versionLabel(null, "1234abcd56"), "UI <code>1234abcd56</code>");
assert.equal(versionLabel("v1.0", "1234abcd56"), "Installiert <code>v1.0</code>");
console.log("week planner revision tests passed");

const test = require("node:test");
const Planner = vm.runInContext("TrvSchedulePanel", context);
context.HTMLElement.prototype.attachShadow = function () {
  this.shadowRoot = {addEventListener() {}, querySelector: () => ({focus() {}})};
};
const week = () => Object.fromEntries([...vm.runInContext("DAYS", context)].map(day => [day, structuredClone(base)]));
const click = (panel, dataset) => panel.onClick({target: {closest: () => ({dataset})}});
async function loadPanel(legacy = false) {
  const panel = new Planner();
  const data = {rooms: [{name: "one", week: week()}, {name: "two", week: week()}]};
  if (legacy) {
    for (const room of data.rooms) delete room.week.holiday;
  } else {
    Object.assign(data, {
      holiday_source: "Baden-Württemberg", holiday_date: "2027-01-01",
      holiday_active: true, holiday_name: "Neujahr",
    });
  }
  const saves = [];
  panel._hass = {callWS: async message => {
    if (message.type === "trv_schedule/set_schedule") {
      saves.push(structuredClone(message));
      data.rooms.find(room => room.name === message.name).week = structuredClone(message.week ?? week());
    }
    return structuredClone(data);
  }};
  await panel.load();
  return {panel, saves};
}

test("Feiertage is an eighth row with independent boundaries, temperatures and rooms", async () => {
  const {panel, saves} = await loadPanel();
  assert.match(panel.shadowRoot.innerHTML, /Feiertage · Baden-Württemberg · 01.01.2027 · Neujahr/);
  assert.equal(panel.shadowRoot.innerHTML.match(/class="dayrow"/g).length, 8);
  assert.match(panel.shadowRoot.innerHTML, /data-boundary="holiday:1"/);
  assert.match(panel.shadowRoot.innerHTML, /data-day="holiday" checked/);
  panel.setBoundary({dataset: {boundary: "holiday:1"}}, 540);
  panel.temperature = 21;
  await click(panel, {slot: "holiday:1"});
  await click(panel, {action: "apply"});
  await panel.save(false);
  assert.deepEqual(saves[0].week.holiday, [base[0], {at: "09:00", temperature: 21}, base[2]]);
  assert.deepEqual(saves[0].week.sunday, base);
  panel.onChange({target: {id: "room", value: "two"}});
  assert.deepEqual(panel.room.week.holiday, base);
});

test("bulk interval edits remain compatible with seven-day servers", async () => {
  const {panel, saves} = await loadPanel(true);
  assert.doesNotMatch(panel.shadowRoot.innerHTML, /<input [^>]*data-day="holiday"/);
  panel.temperature = 21;
  await click(panel, {action: "add"});
  await panel.save(false);
  assert.equal(Object.keys(saves[0].week).length, 7);
  assert.ok(!("holiday" in saves[0].week));
  assert.equal(saves[0].week.monday.length, 5);
});

test("overlong holiday days fail before save and can be fixed or reset to YAML", async () => {
  const {panel, saves} = await loadPanel();
  panel.days.clear();
  panel.onChange({target: {dataset: {day: "holiday"}, checked: true}});
  panel.temperature = 21;
  await click(panel, {action: "add"});
  panel.start = "13:00"; panel.end = "14:00";
  await click(panel, {action: "add"});
  await panel.save(false);
  assert.match(panel.error, /Feiertage · Maximal 6/);
  assert.equal(saves.length, 0);
  assert.equal(panel.room.week.holiday.length, 7);
  assert.deepEqual(panel.room.week.sunday, base);
  panel.temperature = 16;
  await click(panel, {slot: "holiday:5"});
  await click(panel, {action: "apply"});
  assert.equal(panel.room.week.holiday.length, 5);
  await panel.save(true);
  assert.ok(!("week" in saves[0]));
  assert.deepEqual(panel.room.week.holiday, base);
});
