// Payloads tab: a picture of the same name shows on the tile, fetched once per version; no picture = a plain icon;
// only an image data: URL is ever put in an <img>; no auto-refresh pill.
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const assert = require('node:assert/strict');
let Panel;
const sandbox = {
  HTMLElement: class {
    attachShadow() {
      this.shadowRoot = {innerHTML: '', querySelector: () => null, querySelectorAll: () => []};
    }
  },
  customElements: {define: (_name, cls) => { Panel = cls; }},
  alert: (m) => { throw new Error(`unexpected alert: ${m}`); }, requestAnimationFrame: () => {}, console,
  setInterval: () => 0, clearInterval: () => {}, setTimeout: () => 0, clearTimeout: () => {},
};
sandbox.window = sandbox;
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(path.join(__dirname, '../custom_components/ps4_goldhen/frontend/ps4-goldhen-panel.js'), 'utf8'), sandbox);

const PNG = 'data:image/png;base64,iVBORw0KGgo=';

async function main() {
  let items = [
    {name: 'Linux-1gb.bin', size: 21255, picture: 'v1'},
    {name: 'ftp.elf', size: 1500000, picture: null},
    {name: 'evil.bin', size: 10, picture: 'e1'},
  ];
  const calls = [];
  const answers = {
    'Linux-1gb.bin': () => ({payload: 'Linux-1gb.bin', version: 'v1', url: PNG}),
    'evil.bin': () => ({payload: 'evil.bin', version: 'e1', url: 'javascript:alert(1)'}),
  };
  const p = new Panel();
  p._hass = {
    callWS: async (msg) => {
      calls.push(msg);
      if (msg.type === 'ps4_goldhen/list_payloads') {
        return {payloads: items.map((i) => i.name), items, payload_dir: '/config/ps4/payloads'};
      }
      if (msg.type === 'ps4_goldhen/payload_picture') {
        const answer = answers[msg.payload];
        if (!answer) throw new Error('not_found');
        return answer();
      }
      throw new Error(`unexpected ${msg.type}`);
    },
  };
  let renders = 0;
  const realRender = p._render.bind(p);
  p._render = () => { renders += 1; };
  p._tab = 'binloader';
  const render = () => { realRender(); return p.shadowRoot.innerHTML; };
  const pictureCalls = () => calls.filter((c) => c.type === 'ps4_goldhen/payload_picture').map((c) => c.payload);

  await p._loadPayloads();
  await new Promise((r) => setImmediate(r));
  assert.deepEqual(pictureCalls().sort(), ['Linux-1gb.bin', 'evil.bin'], 'only payloads with a picture are asked');
  let out = render();
  assert.match(out, /<h3>Payloads<\/h3>/);
  assert.doesNotMatch(out, /Auto-refresh/);
  assert.doesNotMatch(out.slice(out.indexOf('id="payload-grid"')), /goldhen_logo|BIN\/ELF/, 'no shared logo, no constant type pill');
  assert.match(out, /Linux-1gb\.bin<\/code> → <code>Linux-1gb\.png/);
  assert.match(out, new RegExp(`data-payload="Linux-1gb\\.bin"[^]*?<img src="${PNG.replace(/[+/.]/g, '\\$&')}" alt="">`));
  assert.match(out, /<span class="gm-name">Linux-1gb<\/span><span class="muted gm-sub">BIN · 21 KB<\/span>/);
  assert.match(out, /data-payload="ftp\.elf"[^]*?<ha-icon icon="mdi:chip"><\/ha-icon>[^]*?ELF · 1\.4 MB/);
  assert.match(out, /data-payload="evil\.bin"[^]*?<ha-icon icon="mdi:chip">/, 'a non-image URL is never used');
  assert.doesNotMatch(out, /javascript:/);

  // the next auto-refresh with nothing changed: no new picture calls, no render
  calls.length = 0;
  renders = 0;
  await p._loadPayloads();
  await new Promise((r) => setImmediate(r));
  assert.deepEqual(pictureCalls(), [], 'same versions: nothing fetched again (failed ones included)');
  assert.equal(renders, 0);

  // a replaced picture: fetched again; a removed one: the plain icon; a new payload with a failing picture: icon
  items = [
    {name: 'Linux-1gb.bin', size: 21255, picture: 'v2'},
    {name: 'ftp.elf', size: 1500000, picture: null},
    {name: 'new.bin', size: 5, picture: 'n1'},
  ];
  answers['Linux-1gb.bin'] = () => ({payload: 'Linux-1gb.bin', version: 'v2', url: 'data:image/webp;base64,UklGRg=='});
  await p._loadPayloads();
  await new Promise((r) => setImmediate(r));
  assert.deepEqual(pictureCalls().sort(), ['Linux-1gb.bin', 'new.bin']);
  out = render();
  assert.match(out, /<img src="data:image\/webp;base64,UklGRg==" alt="">/);
  assert.match(out, /data-payload="new\.bin"[^]*?<ha-icon icon="mdi:chip">/);
  assert.equal(p._plPics.has('evil.bin'), false, 'a payload gone from the list drops its picture');

  // the filter still narrows by the full name; empty states
  p._payloadFilter = 'LINUX';
  out = render();
  assert.match(out, /Linux-1gb/);
  assert.doesNotMatch(out, /ftp\.elf/);
  p._payloadFilter = 'zzz';
  assert.match(render(), /No payload matches the filter\./);
  p._payloadFilter = '';
  items = [];
  await p._loadPayloads();
  assert.match(render(), /No payloads yet\. Put a \.bin or \.elf in \/config\/ps4\/payloads\./);

  // an older HA (names only): tiles without pictures, no picture calls
  calls.length = 0;
  p._hass.callWS = async (msg) => { calls.push(msg); return {payloads: ['a.bin'], payload_dir: '/config/ps4/payloads'}; };
  await p._loadPayloads();
  assert.deepEqual(pictureCalls(), []);
  assert.match(render(), /data-payload="a\.bin"[^]*?<span class="gm-name">a<\/span><span class="muted gm-sub">BIN<\/span>/);
  console.log('PASS: payload pictures by name, fetched once per version, plain icon otherwise, image data: URLs only');
}
main().catch((e) => { console.error(e); process.exitCode = 1; });
