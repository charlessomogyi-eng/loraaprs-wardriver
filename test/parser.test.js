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

// --- where a beacon happened: phone fix when fresh, the tracker's own position when the phone's fix is stale ---
{
  const beacon = (fix, pos, kind = 'tx') => ({ kind, fix, pos });
  const phone = (lat, lon, age, spd = 12, acc = 5) => ({ lat, lon, acc, spd, age });
  const trk = { lat: 49.51, lon: -72.76 };
  // fresh fix: the phone wins
  let l = c.evLoc(beacon(phone(49.5, -72.75, 400), trk)); assert.strictEqual(l.src, 'phone'); assert.strictEqual(l.lat, 49.5);
  // 19 s old while moving: stale, so the tracker's position is used (the case seen on the 2026-12-20 drive)
  l = c.evLoc(beacon(phone(49.5, -72.75, 19000), trk)); assert.strictEqual(l.src, 'tracker'); assert.strictEqual(l.lat, 49.51);
  // stale and no tracker position (a tracker without GPS): left out
  assert.strictEqual(c.evLoc(beacon(phone(49.5, -72.75, 19000), null)), null);
  // standing still: a 15 s old fix is still right
  l = c.evLoc(beacon(phone(49.5, -72.75, 15000, 0.1), trk)); assert.strictEqual(l.src, 'phone');
  // but not after a minute
  assert.strictEqual(c.evLoc(beacon(phone(49.5, -72.75, 90000, 0.1), null)), null);
  // fix without an age (older exports) is trusted as before
  l = c.evLoc(beacon({ lat: 49.5, lon: -72.75, acc: 5 }, trk)); assert.strictEqual(l.src, 'phone');
  // poor accuracy on a fresh fix is still left out
  assert.strictEqual(c.evLoc(beacon(phone(49.5, -72.75, 400, 12, 500), trk), 100), null);
  // no phone fix at all but a tracker position: used for our own beacon
  l = c.evLoc(beacon(null, trk)); assert.strictEqual(l.src, 'tracker');
  // another station's packet never borrows its position
  assert.strictEqual(c.evLoc(beacon(phone(49.5, -72.75, 19000), trk, 'rx')), null);
  // a stale-fix beacon lands in the tracker's square, not the stale one
  const sc = c.summarizeCells([{ kind: 'tx', heard: true, fix: phone(49.5, -72.75, 19000), pos: trk }]);
  assert.strictEqual(sc.length, 1); assert.strictEqual(sc[0].key, c.cellOf(49.51, -72.76));
}

// --- export: a result for every beacon, and the Bluetooth link log ---
{
  const sess = { id: 'x', started: '2026-01-01T00:00:00Z', tracker: 'N0CALL-8', app: 't', links: [{ t: 5, state: 'connected', detail: 'KISS' }, { t: 9, state: 'lost' }],
    events: [{ t: 1, kind: 'tx', heard: true, echoes: [{ by: ['W1DIG-10'] }] }, { t: 2, kind: 'tx', heard: false, igates: ['W1GATE-10'] },
             { t: 3, kind: 'tx', heard: false }, { t: 4, kind: 'tx' }, { t: 5, kind: 'rx', raw: 'A>B:x' }] };
  const lines = c.toNdjson(sess).trim().split('\n').map(JSON.parse);
  const ev = lines.filter(o => o.type === 'event');
  assert.deepStrictEqual(ev.map(o => o.result), ['heard', 'heard', 'missed', 'pending', undefined]);
  assert.strictEqual(ev[1].heard, false);                       // the original field is untouched
  assert.strictEqual(lines.filter(o => o.type === 'link').length, 2);
  const back = c.fromNdjson(c.toNdjson(sess));
  assert.strictEqual(back.events.length, 5); assert.deepStrictEqual(back.links.map(l => l.state), ['connected', 'lost']);
  // a file from an older app, with no link lines, still opens
  const old = c.fromNdjson(JSON.stringify({ type: 'session', id: 'o', started: null, tracker: 'N0CALL-8' }) + '\n' + JSON.stringify({ type: 'event', t: 1, kind: 'tx' }) + '\n');
  assert.strictEqual(old.events.length, 1); assert.strictEqual(old.links, undefined);
}

// --- demo drive: made-up sample data, deterministic, and a mix of green and red ---
{
  const d = c.buildDemoSession(), d2 = c.buildDemoSession();
  assert.deepStrictEqual(d, d2);                                 // same every time
  const txs = d.events.filter(e => e.kind === 'tx');
  const green = txs.filter(e => e.heard === true || (e.igates && e.igates.length));
  assert.ok(txs.length >= 40 && txs.length <= 100, 'beacon count ' + txs.length);
  assert.ok(green.length >= 10 && green.length < txs.length - 10, 'a mix of heard and not heard: ' + green.length + '/' + txs.length);
  assert.ok(txs.some(e => e.heard === false && e.igates && e.igates.length), 'has iGate-only beacons');
  assert.ok(d.events.some(e => e.kind === 'rx'), 'has other stations');
  // every echo matches a beacon, every beacon has a fresh phone fix, callsigns are the made-up ones
  for (const e of d.events.filter(e => e.kind === 'echo')) assert.ok(txs.some(x => x.t === e.matched));
  for (const e of txs) assert.strictEqual(c.evLoc(e).src, 'phone');
  assert.ok(txs.every(e => /^N0DEMO-8>/.test(e.raw)));
  // it survives the export and import round trip and gives the same squares
  const back = c.fromNdjson(c.toNdjson(d));
  assert.strictEqual(back.events.length, d.events.length);
  assert.strictEqual(c.summarizeCells(back.events).length, c.summarizeCells(d.events).length);
  const cells = c.summarizeCells(d.events);
  assert.ok(cells.some(x => x.state === 'heard') && cells.some(x => x.state === 'missed'));
  // nowhere near any real station: the demo sits at one fixed made-up spot
  assert.ok(txs.every(e => Math.abs(e.fix.lat - 40.0) < 0.1 && Math.abs(e.fix.lon + 83.0) < 0.15));
}

// --- CSV and GPX exports ---
{
  const d = c.buildDemoSession();
  const csv = c.toCsv(d), rows = csv.trim().split('\r\n');
  const txs = d.events.filter(e => e.kind === 'tx');
  assert.strictEqual(rows.length, txs.length + 1);               // a header and one row per beacon
  assert.strictEqual(rows[0].split(',').length, 13);
  assert.ok(rows.slice(1).every(r => r.split(',').length === 13));
  const heard = txs.filter(e => c.beaconResult(e) === 'heard').length;
  assert.strictEqual(rows.filter(r => r.includes(',heard,')).length, heard);
  assert.ok(rows[1].startsWith('2026-01-01T15:00:00.000Z,'));
  // cells that start like a formula are defused, and commas and quotes are quoted
  const evil = { id: 'x', started: null, tracker: 'N0CALL-8', events: [{ t: 1, kind: 'tx', heard: true, echoes: [{ by: ['=cmd|x'], dt: 2500 }], igates: ['A,"B"'],
    fix: { lat: 1, lon: 2, acc: 5, spd: 10, t: 1, age: 0 } }] };
  const er = c.toCsv(evil).trim().split('\r\n')[1];
  assert.ok(er.includes("'=cmd|x") && er.includes('"A,""B"""'), er);
  assert.ok(er.includes(',36,') && er.endsWith(',2.5,,,'), er);       // 10 m/s is 36 km/h; first repeat 2.5 s after the beacon
  // a beacon with no position at all still gets a row, with empty position cells
  assert.ok(c.toCsv({ events: [{ t: 5, kind: 'tx' }] }).trim().split('\r\n')[1].includes(',,,,,,pending,,,'));
  const gpx = c.toGpx(d);
  assert.ok(gpx.startsWith('<?xml') && gpx.includes('<gpx version="1.1"') && gpx.trim().endsWith('</gpx>'));
  assert.strictEqual((gpx.match(/<wpt /g) || []).length, txs.length);
  assert.ok((gpx.match(/<trkpt /g) || []).length >= txs.length);
  assert.ok(gpx.includes('Heard by N0DEMO-10') && gpx.includes('Not heard'));
  const g2 = c.toGpx({ tracker: 'A<B&"C', events: [{ t: 1, kind: 'tx', heard: false, fix: { lat: 1, lon: 2, acc: 5, spd: 1, t: 1, age: 0 } }] });
  assert.ok(g2.includes('A&lt;B&amp;&quot;C') && !g2.includes('A<B'));
  // well formed: every tag opened is closed (a quick check without an XML library)
  assert.strictEqual((gpx.match(/<(wpt|trkpt|trk|trkseg|metadata)[ >]/g) || []).length, (gpx.match(/<\/(wpt|trkpt|trk|trkseg|metadata)>/g) || []).length);
}

// --- iGate matching: an iGate that changes only the comment still counts; a different position does not ---
{
  const b = { t: 1000000, body: '=3945.00N/08300.00W>Demo drive' };
  const at = (ms, igate, info, rf = 1) => ({ rx_utc: new Date(1000000 + ms).toISOString(), igate, rf, info });
  const m = c.matchIgates([b], [at(3000, 'W1ONE-10', b.body), at(4000, 'W1TWO-10', '=3945.00N/08300.00W>Demo drive SNR=7'),
    at(5000, 'W1FAR-10', '=3946.00N/08300.00W>Demo drive'), at(6000, 'W1NOTRF-10', b.body, 0), at(500000, 'W1LATE-10', b.body)]);
  assert.deepStrictEqual(m.get(b), ['W1ONE-10', 'W1TWO-10']);
  assert.ok(c.samePayload('=/5L!!<*e7>7P[', '=/5L!!<*e7>7P[ extra'));     // same compressed position, longer comment
  assert.ok(!c.samePayload('>status text', '>status text 2'));            // no position: only an exact match counts
  // negative numbers in the CSV stay numbers
  const neg = c.toCsv({ events: [{ t: 1, kind: 'tx', heard: false, fix: { lat: 40, lon: -83.5, acc: 5, spd: 1, t: 1, age: 0 } }] }).trim().split('\r\n')[1];
  assert.ok(neg.includes(',-83.5,') && !neg.includes("'-"), neg);
}

// --- re-score a drive started with the wrong callsign (Settings said -9, the tracker was -8) ---
{
  // made-up positions, nowhere real
  const T0 = Date.UTC(2026, 11, 21, 12, 0, 0);
  const pos = '=3945.00N/08300.00W>';
  const ev = (dt, raw, kind) => ({ t: T0 + dt, kind, raw, fix: { lat: 39.75, lon: -83, acc: 5, spd: 10, t: T0 + dt - 300, age: 300 } });
  const mine = ['N0TEST-8>APLRT1,WIDE1-1:' + pos + 'a', 'N0TEST-8>APLRT1,WIDE1-1:' + pos + 'b', 'N0TEST-8>APLRT1,WIDE1-1:' + pos + 'c'];
  const sess = { id: 'x', started: '2026-12-21T12:00:00Z', tracker: 'N0TEST-9', events: [
    ev(0, mine[0], 'rx'),                                                    // own beacon, logged as "other"
    ev(3000, 'N0TEST-8>APLRT1,N0DIGI-10*,WIDE1-1:' + pos + 'a', 'rx'),       // the digipeater's repeat of beacon 1
    ev(60000, mine[1], 'rx'),                                                // beacon 2, no repeat
    ev(120000, mine[2], 'rx'),
    ev(125000, 'N0TEST-8>APLRT1,N0DIGI-10*,WIDE1-1:' + pos + 'c{abcd}', 'rx'), // repeat with a signal trailer: still matches
    ev(130000, 'N0OTHR-7>APLRG1,WIDE1-1:' + pos + 'z', 'rx'),                // a different station stays "other"
    ev(400000, 'N0TEST-8>APLRT1,N0DIGI-10*:' + pos + 'a', 'rx'),             // same text as beacon 1 but far too late to be its repeat
  ] };
  const before = JSON.stringify(sess);
  assert.strictEqual(c.guessCallsign(sess), 'N0TEST-8');
  const r = c.rescoreSession(sess, ' n0test-8 ');
  assert.strictEqual(JSON.stringify(sess), before);                          // the original is untouched
  const d = r.session;
  assert.strictEqual(d.tracker, 'N0TEST-8');
  assert.deepStrictEqual(d.events.map(e => e.kind), ['tx', 'echo', 'tx', 'tx', 'echo', 'rx', 'echo']);
  assert.deepStrictEqual(r.before, { tx: 0, heard: 0 });
  assert.deepStrictEqual(r.after, { tx: 3, heard: 2 });
  assert.strictEqual(d.events[0].heard, true);
  assert.deepStrictEqual(d.events[0].echoes.map(x => [x.by, x.dt]), [[['N0DIGI-10'], 3000]]);
  assert.strictEqual(d.events[1].matched, T0);
  assert.strictEqual(d.events[2].heard, false);                              // beacon 2 got no repeat
  assert.strictEqual(d.events[3].heard, true);
  assert.strictEqual(d.events[4].rxt && d.events[4].rxt.raw, 'abcd');
  assert.deepStrictEqual(d.events[5].by, []);                                // the other station: no used digipeater
  assert.strictEqual(d.events[6].matched, undefined);                        // too late for any beacon
  assert.strictEqual(d.events[0].fix.age, 300);                              // fixes kept
  // running it again gives the same answer
  assert.strictEqual(JSON.stringify(c.rescoreSession(d, 'N0TEST-8').session), JSON.stringify(d));
  // the other way: as a different callsign the beacons become "others" again and lose their results
  const back = c.rescoreSession(d, 'N0TEST-9').session;
  assert.ok(back.events.every(e => e.kind === 'rx'));
  assert.ok(back.events.every(e => e.body === undefined && e.heard === undefined && e.echoes === undefined));
  // iGate results already on a beacon that stays a beacon are kept; a wider window can change a match
  const withGate = JSON.parse(JSON.stringify(d)); withGate.events[2].igates = ['N0GATE-10'];
  const kept = c.rescoreSession(withGate, 'N0TEST-8').session;
  assert.deepStrictEqual(kept.events[2].igates, ['N0GATE-10']);
  assert.strictEqual(c.beaconResult(kept.events[2]), 'heard');
  assert.strictEqual(c.rescoreSession(sess, 'N0TEST-8', 400).session.events[0].echoes.length, 2);   // 400 s window also takes the late repeat
  // a line that is not a packet stays as it was; an empty drive is fine
  const odd = c.rescoreSession({ events: [{ t: 1, kind: 'bad', raw: 'garbage' }, { t: 2, kind: 'rx', raw: 'garbage' }] }, 'N0TEST-8').session;
  assert.deepStrictEqual(odd.events.map(e => e.kind), ['bad', 'rx']);
  assert.deepStrictEqual(c.rescoreSession({ events: [] }, 'N0TEST-8').after, { tx: 0, heard: 0 });
  assert.strictEqual(c.guessCallsign({ events: [] }), '');
}

// --- a beacon logged late (page in the background, packets delivered when the phone woke up) is still matched to its iGate copy ---
{
  const T = Date.UTC(2026, 11, 21, 12, 0, 0);
  const body = '=3945.00N/08300.00W>late one';
  const fresh = { t: T, kind: 'tx', body, fix: { t: T - 300, age: 300 } };
  const late = { t: T + 510000, kind: 'tx', body, fix: { t: T, age: 510000 } };       // logged 8.5 minutes after its last fix
  assert.ok(!c.lateLogged(fresh) && c.lateLogged(late) && !c.lateLogged({ t: 1, kind: 'tx' }) && !c.lateLogged(null));
  assert.strictEqual(c.beaconFrom(late), T);
  assert.strictEqual(c.beaconFrom(fresh), T);
  // the iGate heard it 3 minutes after the last fix, five minutes before the app logged it
  const pk = { rx_utc: new Date(T + 180000).toISOString(), igate: 'N0GATE-10', rf: 1, info: body };
  assert.deepStrictEqual(c.matchIgates([late], [pk]).get(late), ['N0GATE-10']);
  assert.strictEqual(c.matchIgates([fresh], [pk]).size, 0);                           // for a normal beacon that is far too late
  // before the last fix is still too early
  assert.strictEqual(c.matchIgates([late], [Object.assign({}, pk, { rx_utc: new Date(T - 20000).toISOString() })]).size, 0);
}

// --- the app's own diagnostic lines travel in the NDJSON export and come back on import; old files without them still load ---
{
  const sess = { id: 'd', started: '2026-12-22T12:00:00Z', tracker: 'N0TEST-8', app: 'x', events: [{ t: 5, kind: 'rx', raw: 'N0OTHR-7>APLRG1:>hi' }],
    links: [{ t: 3, state: 'connected', detail: 'KISS' }], diag: [{ t: 10, k: 'hidden' }, { t: 20, k: 'visible', d: { hidden_s: 10 } }, { t: 30, k: 'stalled', d: { s: 12 } }] };
  const text = c.toNdjson(sess);
  assert.strictEqual(text.trim().split('\n').filter(l => JSON.parse(l).type === 'diag').length, 3);
  const back = c.fromNdjson(text);
  assert.deepStrictEqual(back.diag, sess.diag);
  assert.strictEqual(back.events.length, 1);                      // diag lines are not events
  assert.deepStrictEqual(back.links, sess.links);
  assert.strictEqual(c.fromNdjson(c.toNdjson({ id: 'e', started: 'x', events: [] })).diag, undefined);
  // a re-score keeps the diagnostic lines
  assert.deepStrictEqual(c.rescoreSession(sess, 'N0TEST-8').session.diag, sess.diag);
}

// --- following the car: keep the newest beacon on screen; follow comes back by itself while driving; the tracker-link strip ---
{
  const LAT = 40, W = 390, H = 490;
  // a beacon 0.5 km behind at zoom 13: nothing to do
  assert.strictEqual(c.followZoom(LAT, -500, 0, W, H, 13), null);
  // 2 km behind on a highway: zoom out right away (to 12, half-level steps, never below 10)
  assert.strictEqual(c.followZoom(LAT, -2000, 0, W, H, 13), 12);
  assert.strictEqual(c.followZoom(LAT, -60000, 0, W, H, 13), 10);
  // zoomed out to 11 and the beacons are close again: zoom back in to 13, but not for one level of slack or less
  assert.strictEqual(c.followZoom(LAT, -500, 0, W, H, 11), 13);
  assert.strictEqual(c.followZoom(LAT, -1000, 0, W, H, 12), null);
  // a beacon straight north uses the map's height, not its width
  assert.strictEqual(c.followZoom(LAT, 0, 2500, W, H, 13), 12);
  assert.strictEqual(c.followZoom(LAT, 0, 0, 0, 0, 13), null);                       // map not laid out yet
  // follow comes back only while moving, with a fresh fix, 8 s after the last touch
  const now = 1000000, fix = { t: now - 1000, spd: 15 };
  assert.ok(c.refollowDue(now, now - 9000, fix));
  assert.ok(!c.refollowDue(now, now - 5000, fix));                                    // finger was just on the map
  assert.ok(!c.refollowDue(now, now - 9000, { t: now - 1000, spd: 0.5 }));           // parked: leave the map where the person put it
  assert.ok(!c.refollowDue(now, now - 9000, { t: now - 1000, spd: null }));
  assert.ok(!c.refollowDue(now, now - 9000, { t: now - 30000, spd: 15 }));           // stale GPS
  assert.ok(!c.refollowDue(now, now - 9000, null));
  // the red strip: only when a tracker should be connected and is not
  assert.deepStrictEqual(c.linkBarState(null, false, false), { show: false });
  assert.deepStrictEqual(c.linkBarState({ t: now }, true, false), { show: false });
  assert.strictEqual(c.linkBarState({ t: now }, false, true).level, 'warn');
  const bar = c.linkBarState({ t: new Date(2026, 11, 22, 11, 53, 40).getTime() }, false, false);
  assert.ok(bar.show && bar.level === 'bad' && bar.text.includes('since 11:53') && bar.text.includes('Tap here to reconnect'));
}

// --- the moving strip: moves only while connected with a recent beacon ---
{
  const now = 1e12, go = (up, last) => c.driveBarState(up, last, now);
  assert.strictEqual(go(false, now).show, false);
  assert.ok(go(true, 0).show && !go(true, 0).go);
  assert.deepStrictEqual(go(true, now - 599000), { show: true, go: true, text: 'You are now wardriving' });
  assert.ok(!go(true, now - 720000).go && go(true, now - 720000).text.includes('12 minutes'));
}

// --- one hearing is one beacon, "not heard" waits for the server, drive summary and comparison ---
{
  const T = Date.UTC(2026, 0, 1), same = '=/abcdefgh>x', at = s => new Date(T + s * 1000).toISOString();
  const parked = [0, 15, 30, 45].map(s => ({ t: T + s * 1000, kind: 'tx', body: same }));
  let m = c.matchHearings(parked, [{ rf: 1, igate: 'G-10', rx_utc: at(32), info: same, direct: true, rssi: -101, snr: 2.5 }]);
  assert.strictEqual(m.size, 1);                                  // a parked tracker repeats itself: one packet must not turn four beacons green
  assert.deepStrictEqual(m.get(parked[2]), [{ call: 'G-10', direct: true, rssi: -101, snr: 2.5 }]);
  m = c.matchHearings(parked, [32, 47].map(s => ({ rf: 1, igate: 'G-10', rx_utc: at(s), info: same })));
  assert.ok(m.size === 2 && m.has(parked[2]) && m.has(parked[3]));
  m = c.matchHearings(parked, [{ rf: 1, igate: 'G-10', rx_utc: at(32), info: same, direct: false, rssi: -60 }]);
  assert.deepStrictEqual(m.get(parked[2]), [{ call: 'G-10', direct: false }]);     // that signal is the digipeater's, not ours
  const late = [0, 1, 2].map(i => ({ t: T + 600000 + i, kind: 'tx', body: same, fix: { t: T, age: 600000 } }));   // logged together after a pause
  assert.strictEqual(c.matchHearings(late, [30, 60, 90].map(s => ({ rf: 1, igate: 'G-10', rx_utc: at(s), info: same }))).size, 3);

  assert.strictEqual(c.beaconResult({ heard: false, ask: 1 }), 'pending');
  assert.strictEqual(c.beaconResult({ heard: false }), 'missed');
  assert.strictEqual(c.beaconResult({ heard: false, ask: 1, igates: ['G-10'] }), 'heard');

  const demo = c.buildDemoSession(), st = c.driveStats(demo);
  assert.ok(st.tx === 58 && st.heard === 20 && st.missed === 38, JSON.stringify(st));
  assert.ok(st.km > 18 && st.km < 21 && st.far && st.far.km > 1 && st.by['N0DEMO-5'] > 0, JSON.stringify(st));
  demo.note = 'roof antenna';
  const back = c.fromNdjson(c.toNdjson(demo));
  assert.ok(back.note === 'roof antenna' && back.gates['N0DEMO-5'].length === 2 && back.events.find(e => e.hits).hits[0].rssi < 0);

  const mk = (rssi, off) => ({ events: [0, 1, 2, 3].map(i => ({ t: T + i * 60000, kind: 'tx', heard: false, fix: { lat: 40 + i * 0.01 + off, lon: -83, acc: 5, spd: 5, age: 0 },
    igates: i < 3 ? ['G-10'] : [], hits: i < 3 ? [{ call: 'G-10', direct: true, rssi: rssi - i * 10 }] : [] })) });
  const r = c.compareDrives(mk(-70, 0), mk(-80, 0), { lat: 40, lon: -83 }, [0, 1, 2, 5], 'G-10');
  assert.ok(r.a.n === 4 && r.a.heard === 3 && r.spots.length === 4 && r.spotA === 3 && r.spotB === 3 && r.signalDiff === 10 && r.signalSpots === 3, JSON.stringify(r));
  assert.ok(Math.abs(r.a.far - 2.22) < 0.02 && r.bands.length === 3, JSON.stringify(r.bands));
  assert.strictEqual(c.compareDrives(mk(-70, 0), mk(-70, 0.004), { lat: 40, lon: -83 }, [0], 'G-10').spots.length, 0);
}

// Driving to a node: the link, and the nearest ones first
{
  assert.strictEqual(c.driveUrl(40.25, -74.0831234), 'https://www.google.com/maps/dir/?api=1&destination=40.25000%2C-74.08312&travelmode=driving');
  const near = c.nearestNodes([{ call: 'FAR', lat: 41, lon: -83 }, { call: 'NEAR', lat: 40.1, lon: -83 }, { call: 'BAD', lat: null, lon: 1 }, null], { lat: 40, lon: -83 }, 5);
  assert.deepStrictEqual(near.map(n => n.call), ['NEAR', 'FAR']);
  assert.ok(Math.abs(near[0].km - 11.1) < 0.1);
  assert.deepStrictEqual(c.nearestNodes(undefined, { lat: 0, lon: 0 }, 5), []);
}


// --- squares for sharing: ends of every drive trimmed, green wins, waiting beacons and short drives left out ---
{
  const ev = (k, heard) => ({ kind: 'tx', t: Date.UTC(2027, 0, 1, 12, k), heard, fix: { lat: 45 + k * 0.01, lon: -100, acc: 5, age: 0 } });
  const s = { events: [] }; for (let k = 0; k < 14; k++) s.events.push(ev(k, k % 2 === 0));
  const ends = c.driveEnds(s), sq = c.squaresToShare(s, ends);
  assert.strictEqual(ends.length, 2);
  assert(sq.length >= 8 && sq.length < 14);
  for (const [x, y, h, day] of sq) {
    const b = c.cellBounds(`16/${x}/${y}`), mid = { lat: (b.north + b.south) / 2, lon: (b.west + b.east) / 2 };
    assert(ends.every(p => c.kmBetween(p, mid) >= 1.5)); assert(h === 0 || h === 1); assert.strictEqual(day % 86400, 0);
  }
  assert(sq.some(q => q[2] === 0) && sq.some(q => q[2] === 1));
  const home = { lat: 45.06, lon: -100 };
  assert(c.squaresToShare(s, [...ends, home]).length < sq.length);
  assert(c.squaresToShare(s, []).length > sq.length);      // start and end not hidden: nothing trimmed
  s.events.push(ev(3, true)); assert(c.squaresToShare(s, ends).filter(q => q[2]).length === sq.filter(q => q[2]).length + 1);
  assert.deepStrictEqual(c.squaresToShare({ events: s.events.slice(0, 9) }, []), []);
}
console.log('all parser tests passed');
