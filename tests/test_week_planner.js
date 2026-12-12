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
