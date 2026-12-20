// Tests the pure parsing code embedded in site/wardriver/app/index.html.
// Run: node test/parser.test.js   (exits non-zero on failure)
const fs = require('fs');
const path = require('path');
const assert = require('assert');

const html = fs.readFileSync(path.join(__dirname, '..', 'site', 'wardriver', 'app', 'index.html'), 'utf8');
const m = html.match(/<script id="core">([\s\S]*?)<\/script>/);
if (!m) throw new Error('core script block not found');
const mod = { exports: {} };
new Function('module', 'exports', m[1])(mod, mod.exports);
const c = mod.exports;

// --- helpers to build AX.25 / KISS frames ---
function addr(call, ssid, h, last) {
  const b = [];
  for (const ch of call.padEnd(6, ' ')) b.push(ch.charCodeAt(0) << 1);
  b.push(0x60 | (ssid << 1) | (h ? 0x80 : 0) | (last ? 1 : 0));
  return b;
}
function frame(src, dst, digis, info) {
  const b = [...addr(dst, 0, false, false), ...addr(src[0], src[1], false, digis.length === 0)];
  digis.forEach((d, i) => b.push(...addr(d[0], d[1], d[2], i === digis.length - 1)));
  b.push(0x03, 0xf0);
  for (const ch of info) b.push(ch.charCodeAt(0));
  return b;
}
function kiss(b) {
  const o = [0xC0, 0x00];
  for (const x of b) {
    if (x === 0xC0) o.push(0xDB, 0xDC);
    else if (x === 0xDB) o.push(0xDB, 0xDD);
    else o.push(x);
  }
  o.push(0xC0);
  return o;
}

const ME = 'N0CALL-8';
const tx = frame(['N0CALL', 8], 'APLRT1', [['WIDE1', 1, false]], '!4000.00N/07500.00W>test');
const echo = frame(['N0CALL', 8], 'APLRT1', [['W1DIG', 10, true], ['WIDE1', 0, true]], '!4000.00N/07500.00W>test{bo!H}');

// Feed in two arbitrary chunks to prove split-chunk handling.
const out = [];
const feed = c.makeKissParser(f => out.push(c.ax25ToTnc2(f)));
const all = [...kiss(tx), ...kiss(echo)];
feed(all.slice(0, 10)); feed(all.slice(10));

assert.deepStrictEqual(out, [
  'N0CALL-8>APLRT1,WIDE1-1:!4000.00N/07500.00W>test',
  'N0CALL-8>APLRT1,W1DIG-10,WIDE1*:!4000.00N/07500.00W>test{bo!H}',
]);

const p0 = c.parseTnc2(out[0]);
const p1 = c.parseTnc2(out[1]);
assert.strictEqual(c.classify(p0, ME), 'tx');
assert.strictEqual(c.classify(p1, ME), 'echo');
assert.deepStrictEqual(c.repeaters(p1.path), ['W1DIG-10']);
assert.strictEqual(c.stripRxt(p1.info), p0.info);

assert.deepStrictEqual(c.extractRxt(p1.info).hops, [{ rssi_dbm: -65, snr_db: 10.5, freq_err_hz: -2500 }]);
// Worked example from the RXT v1 spec (two hops).
assert.deepStrictEqual(c.extractRxt('x{)!AC1W%J}').hops, [
  { rssi_dbm: -122, snr_db: -9, freq_err_hz: -208 },
  { rssi_dbm: -114, snr_db: 4.5, freq_err_hz: -2075 },
]);


// --- APRS positions (examples from the APRS 1.0.1 spec, not real stations) ---
const near = (a, b, tol = 1e-4) => assert.ok(Math.abs(a - b) < tol, `${a} != ${b}`);
let pos = c.parsePosition('!4903.50N/07201.75W-Test 001234');
near(pos.lat, 49.058333); near(pos.lon, -72.029167);
assert.strictEqual(pos.symbol, '-'); assert.strictEqual(pos.compressed, false);
pos = c.parsePosition('@092345z4903.50N/07201.75W>');                 // with timestamp
near(pos.lat, 49.058333); assert.strictEqual(pos.symbol, '>');
pos = c.parsePosition('=/5L!!<*e7>7P[');                               // compressed
near(pos.lat, 49.5); near(pos.lon, -72.75); assert.strictEqual(pos.symbol, '>'); assert.strictEqual(pos.compressed, true);
pos = c.parsePosition('!4903.50S\\07201.75E#');
near(pos.lat, -49.058333); near(pos.lon, 72.029167);
assert.strictEqual(c.parsePosition(':N0CALL   :hello'), null);           // a message, not a position
assert.strictEqual(c.parsePosition('>status text'), null);

// --- coverage cells ---
assert.strictEqual(c.cellOf(0.0001, 0.0001), '16/32768/32767');
assert.strictEqual(c.cellOf(-0.0001, -0.0001), '16/32767/32768');
const b = c.cellBounds(c.cellOf(49.5, -72.75));
assert.ok(b.south <= 49.5 && 49.5 <= b.north && b.west <= -72.75 && -72.75 <= b.east);
assert.ok((b.east - b.west) * 111 * Math.cos(49.5 * Math.PI / 180) < 0.5);   // under half a km wide

const fx = (lat, lon, acc = 5) => ({ lat, lon, acc });
const evs = [
  { kind: 'tx', heard: true, echoes: [{ by: ['W1DIG-10'] }], fix: fx(49.5, -72.75) },
  { kind: 'tx', heard: false, fix: fx(49.5001, -72.7501) },             // same cell
  { kind: 'tx', heard: false, fix: fx(49.6, -72.75) },                  // another cell
  { kind: 'tx', fix: fx(49.7, -72.75) },                                // still waiting
  { kind: 'tx', heard: true, fix: fx(49.8, -72.75, 500) },              // bad fix: left out
  { kind: 'tx', heard: true, fix: null },                               // no fix: left out
  { kind: 'rx', fix: fx(49.5, -72.75) },                                // not ours: left out
];
const cells = c.summarizeCells(evs, 100);
assert.strictEqual(cells.length, 3);
const byKey = Object.fromEntries(cells.map(x => [x.key, x]));
const c1 = byKey[c.cellOf(49.5, -72.75)];
assert.deepStrictEqual([c1.state, c1.beacons, c1.heard, c1.missed], ['heard', 2, 1, 1]);
assert.deepStrictEqual(c1.by, { 'W1DIG-10': 1 });
assert.strictEqual(byKey[c.cellOf(49.6, -72.75)].state, 'missed');
assert.strictEqual(byKey[c.cellOf(49.7, -72.75)].state, 'pending');

// --- NDJSON round trip, and old JSON exports still open ---
const sess = { id: 'abc', started: '2026-01-01T00:00:00.000Z', tracker: 'N0CALL-8', events: [
  { t: 1, kind: 'tx', raw: out[0], body: 'x', fix: fx(49.5, -72.75) }, { t: 2, kind: 'bad', raw: '(not a valid AX.25 frame) c0 00' }] };
const nd = c.toNdjson(sess);
assert.strictEqual(nd.trim().split('\n').length, 3);
const back = c.fromNdjson(nd);
assert.strictEqual(back.tracker, 'N0CALL-8');
assert.deepStrictEqual(back.events, sess.events);
assert.deepStrictEqual(c.fromNdjson(JSON.stringify(sess, null, 1)).events, sess.events);
assert.strictEqual(c.hex([0xc0, 0x0a]), 'c0 0a');

// --- iGate hearings from the server count as heard ---
const T = Date.parse('2026-01-01T12:00:00Z');
const bA = { kind: 'tx', t: T, body: '!4930.00N/07245.00W>a', heard: false, fix: fx(49.5, -72.75) };
const bB = { kind: 'tx', t: T + 60000, body: '!4930.00N/07245.00W>b', heard: false, fix: fx(49.6, -72.75) };
const pk = [
  { rx_utc: '2026-01-01T12:00:03+00:00', rf: 1, igate: 'W1GATE-10', info: bA.body },
  { rx_utc: '2026-01-01T12:00:04+00:00', rf: 1, igate: 'W1GATE-10', info: bA.body },   // duplicate gate listed once
  { rx_utc: '2026-01-01T12:00:05+00:00', rf: 0, igate: 'T2TEST', info: bA.body },      // internet, not RF: ignored
  { rx_utc: '2026-01-01T12:30:00+00:00', rf: 1, igate: 'W1GATE-11', info: bB.body },   // far too late: ignored
];
const mi = c.matchIgates([bA, bB], pk);
assert.deepStrictEqual(mi.get(bA), ['W1GATE-10']);
assert.strictEqual(mi.has(bB), false);
bA.igates = mi.get(bA);
const cs = c.summarizeCells([bA, bB]);
const ca = cs.find(x => x.key === c.cellOf(49.5, -72.75));
assert.strictEqual(ca.state, 'heard'); assert.deepStrictEqual(ca.by, { 'W1GATE-10 (iGate)': 1 });
assert.strictEqual(cs.find(x => x.key === c.cellOf(49.6, -72.75)).state, 'missed');

console.log('all parser tests passed');
