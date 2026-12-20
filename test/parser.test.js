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

console.log('all parser tests passed');
