'use strict';
// The snapshot bank's change to the preset's slots (focus_view.js focusSlotPlan, slots(), slotNext, gridStep), run
// against a fake HX Edit whose snapshot recall lands only on a later tick, as snapshot_grid_probe.cjs does.
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const file = path.join(__dirname, '..', 'src', 'focus_view.js');
const source = fs.readFileSync(file, 'utf8').split(String.fromCharCode(13)).join('');
function inner(name) {
  const start = source.indexOf('\n  function ' + name + '(');
  return source.slice(start + 1, source.indexOf('\n  }\n', start) + 4);
}
function outer(name) {
  const start = source.indexOf('\nfunction ' + name + '(');
  return source.slice(start + 1, source.indexOf('\n}\n', start) + 2);
}
const code = [...['gridPreset', 'gridStep', 'slotKept', 'slotLost', 'slotNames', 'slotWrite', 'slotNext', 'slots'].map(inner),
  ...['focusSameValue', 'focusGridStep', 'focusSlotPlan'].map(outer)].join('\n');

// Snapshots A, B, C: one block, its on/off and one value (Drive) moved by snapshots.
function run(command, {current = 0, lag = 2, ticks = 80, during = () => {}, discard = false} = {}) {
  const c = vm.createContext({});
  vm.runInContext(`
    let clock = 1000;
    const Date = {now: () => clock};
    const editor = {isNull: () => false, equals(other) { return other === this; }};
    let changed = false, current = ${current}, gridJob = null, recalls = [], pending = [], notices = [], header = {setlist: 2, preset: 5};
    const device = [{name: 'A', on: true, Drive: 1}, {name: 'B', on: false, Drive: 2}, {name: 'C', on: true, Drive: 3}];
    const GRID_LANDED_MS = 1000, GRID_LATEST_MS = 5000, parameters = {}, namEngines = [];
    const send = message => { if (message.type === 'dspNotice') notices.push(message.text); };
    const endDrag = () => {}, finish = () => {};
    const namView = {presetHeader: () => header};
    const focusSnapshot = () => ({blocks: []});
    let live = {...device[current]};            // what is being played; device: the preset's own record of each snapshot
    const at = n => n === current ? live : device[n];
    const focusBank = () => ({current, slots: device.map((s, n) => ({name: s.name, blocks: {'dsp0.block1': {model: 'M', on: at(n).on, values: {Drive: at(n).Drive}}}}))});
    const field = key => key === '@enabled' ? 'on' : key;
    const targetBinding = {
      peekGlobal: () => current,
      peekValue: (e, dsp, id, key) => live[field(key)],
      peekTree: (e, group, key) => device[Number(group.slice(8))][key.startsWith('blocks.') ? 'on' : 'Drive'],
      recallSnapshot: (e, n) => { recalls.push(n); pending.push({n, due: ${lag}}); },
      setValue: (e, dsp, id, key, value) => { live[field(key)] = value; },
      renameSnapshot: (e, n, name) => { device[n].name = name; },
    };
    ${code}
    function tick() {
      if (gridJob) gridStep();
      clock += 250;
      for (const recall of pending) recall.due--;
      while (pending.length && pending[0].due <= 0) {     // leaving a snapshot: its edits kept, or dropped
        if (!${discard}) device[current] = {...live, name: device[current].name};
        current = pending.shift().n; live = {...device[current]};
      }
    }
  `, c);
  const world = text => vm.runInContext(text, c);
  world(`slots(${JSON.stringify({place: '2:5', ...command})})`);
  for (let tick = 0; tick < ticks; tick++) { during(world, tick); world('tick()'); }
  return JSON.parse(world('JSON.stringify({device: device.map((s, n) => ({...at(n), name: s.name})), current, recalls, notices, gridJob})'));
}

const results = [];
function check(name, fn) { fn(); results.push(name); }
const entry = {name: 'LEAD', blocks: {'dsp0.block1': {model: 'M', on: true, values: {Drive: 9}}}};

check('a bank snapshot dropped on another slot lands there, and the one that was on comes back', () => {
  const d = run({slot: 1, entry});
  assert.deepEqual(d.device, [{name: 'A', on: true, Drive: 1}, {name: 'LEAD', on: true, Drive: 9}, {name: 'C', on: true, Drive: 3}]);
  assert.deepEqual(d.recalls, [1, 0]);
  assert.equal(d.current, 0);
  assert.equal(d.gridJob, null);
  assert.deepEqual(d.notices, []);
});

check('dropped on the snapshot that is on: written with no recall', () => {
  const d = run({slot: 0, entry});
  assert.deepEqual(d.device[0], {name: 'LEAD', on: true, Drive: 9});
  assert.deepEqual(d.recalls, []);
  assert.equal(d.gridJob, null);
});

check('a slot dragged up shifts the ones between, whichever snapshot is on', () => {
  for (const current of [0, 1, 2]) {
    const d = run({source: 2, target: 0}, {current});
    assert.deepEqual(d.device, [{name: 'C', on: true, Drive: 3}, {name: 'A', on: true, Drive: 1}, {name: 'B', on: false, Drive: 2}], `on ${current}`);
    assert.equal(d.current, current);
    assert.equal(d.gridJob, null);
  }
});

check('another preset part way: nothing more is written or recalled', () => {
  const d = run({source: 2, target: 0}, {during: (world, tick) => { if (tick === 2) world('header = {setlist: 2, preset: 6}'); }});
  assert.deepEqual(d.device[1], {name: 'B', on: false, Drive: 2});
  assert.equal(d.gridJob, null);
  assert.equal(d.notices.length, 1);
});

check('blocks and controls the preset does not have are left out and said', () => {
  const d = run({slot: 1, entry: {name: 'B', blocks: {'dsp0.block1': {model: 'M', values: {Tone: 1}}, 'dsp1.block2': {model: 'X', values: {}}}}});
  assert.deepEqual(d.recalls, []);
  assert.equal(d.notices.length, 1);
});

check('a request made on another preset changes nothing', () => {
  const d = run({slot: 1, entry, place: '2:6'});
  assert.deepEqual(d.recalls, []);
  assert.equal(d.device[1].name, 'B');
});

check('a Floor that discards snapshot edits: said, and no slot or name is left half changed', () => {
  for (const command of [{slot: 1, entry}, {source: 2, target: 0}]) {
    const d = run(command, {discard: true, current: 1 === command.slot ? 0 : 1});
    assert.deepEqual(d.device, [{name: 'A', on: true, Drive: 1}, {name: 'B', on: false, Drive: 2}, {name: 'C', on: true, Drive: 3}]);
    assert.equal(d.current, command.entry ? 0 : 1);
    assert.equal(d.gridJob, null);
    assert.ok(d.notices.length === 1 && /Snapshot Edits to Recall/.test(d.notices[0]));
  }
});

console.log(JSON.stringify(results));
