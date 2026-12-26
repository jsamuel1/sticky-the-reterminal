// The script of tools/vdev/viewer.html against a stub page and a server that
// answers when the test says. Synthetic sound only. Run by test_viewer.py.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import vm from "node:vm";

const html = readFileSync(new URL("../../tools/vdev/viewer.html", import.meta.url), "utf8");
const script = html.match(/<script>([^]*)<\/script>/)[1];
const settle = async () => { for (let i = 0; i < 20; ++i) await new Promise(setImmediate); };

class Element {
  constructor(id = "") { this.id = id; this.attributes = {}; this.children = []; this.textContent = ""; this.width = 320; this.height = 480; }
  setAttribute(k, v) { this.attributes[k] = String(v); }
  getAttribute(k) { return this.attributes[k]; }
  append(...c) { this.children.push(...c.filter(x => x instanceof Element)); }
  replaceChildren(...c) { this.children = c; }
  setPointerCapture() {}
  getContext() { return { drawImage() {} }; }
  getBoundingClientRect() { return { left: 0, top: 0, width: this.width, height: this.height }; }
}

function open() {
  const elements = {}, requests = [], sources = [], permissions = [];
  let now = 1000;
  const get = id => elements[id] ??= new Element(id);
  class AudioContext {
    constructor() { this.closed = false; }
    createScriptProcessor() { const p = { connect() {} }; sources.push(p); return p; }
    createMediaStreamSource() { return { connect: p => p }; }
    close() { this.closed = true; }
  }
  const world = {
    document: { getElementById: get, createElement: () => new Element() },
    location: { hash: "" }, performance: { timeOrigin: 0, now: () => now },
    navigator: { mediaDevices: { getUserMedia: () => new Promise((yes, no) => permissions.push({ yes, no })) } },
    fetch: (_, o) => new Promise(answer => requests.push({ body: JSON.parse(o.body), answer: d => answer({ ok: true, json: async () => d }) })),
    AudioContext, Image: class {}, Option: class extends Element {}, addEventListener: (k, f) => { world["on" + k] = f; },
    setInterval: () => 0, setTimeout: f => { setImmediate(f); }, btoa, atob, console,
  };
  vm.runInNewContext(script, world);
  const boots = { reterminal: 1, fnk0104s: 1, amoled18: 1 };
  const p = {
    get, requests, sources, permissions, boots, world,
    pass: ms => { now += ms; },
    /** Answer the request in flight as its board would, and return its body. */
    async answer(extra = {}) {
      const r = requests.shift();
      const eink = r.body.board === "reterminal";
      r.answer({ seq: 9, events: [], error: "", boot: boots[r.body.board], mic_on: false, fixture: 440, link: true,
        info: { board: r.body.board, name: r.body.board, width: 320, height: 480, buttons: eink ? { ok: 0, up: 1 } : { ok: 0 }, caps: { eink } },
        state: { card_id: "c", rotation: 0, locked: false, inputs: {}, faults: [] }, ...extra });
      await settle();
      return r.body;
    },
    board: name => get("boards").children.find(b => b.textContent === name).onclick(),
    verb: text => get("verb").onsubmit({ preventDefault() {}, target: { v: { value: text } } }),
    button: i => get("buttons").children[i],
    finger: (kind, x, y, id = 1) => get("glass")["onpointer" + kind]({ type: "pointer" + kind, pointerId: id, clientX: x, clientY: y }),
    stream: () => { const t = { stopped: false, stop() { this.stopped = true; } }; return { t, getTracks: () => [t] }; },
    say: (n = 1) => sources.at(-n).onaudioprocess({ inputBuffer: { getChannelData: () => new Float32Array(1024).fill(.5) } }),
  };
  return p;
}
const kinds = body => body.ops.map(o => o.op);

test("an action goes to the board it was made on, though a poll was in flight", async () => {
  const p = open();
  p.verb("page settings");           // the first poll is still held
  p.board("fnk0104s");
  p.verb("status");
  assert.deepEqual((await p.answer()).ops, []);
  const left = await p.answer(), shown = await p.answer();
  assert.deepEqual([left.board, left.view, left.ops.map(o => o.text)], ["reterminal", false, ["page settings"]]);
  assert.deepEqual([shown.board, shown.view, shown.ops.map(o => o.text)], ["fnk0104s", true, ["status"]]);
});

test("a held poll keeps both edges, their order and their times", async () => {
  const p = open();
  p.finger("down", 10, 20);
  p.pass(30); p.finger("move", 12, 22);
  p.pass(50); p.finger("up", 12, 22);
  p.pass(200); p.finger("down", 12, 22);
  p.pass(80); p.finger("up", 12, 22);
  await p.answer();
  const { ops } = await p.answer();
  assert.deepEqual(ops.map(o => [o.down, o.at - ops[0].at]), [[true, 0], [true, 30], [false, 80], [true, 280], [false, 360]]);
});

test("a gesture ends on the board it began on", async () => {
  const p = open();
  await p.answer();
  p.finger("down", 10, 20);
  assert.equal((await p.answer()).board, "reterminal");
  p.button(1).onpointerdown({ pointerId: 2 });
  p.board("amoled18");
  p.finger("up", 10, 20);            // the hand lifts after the switch
  const seen = [];
  while (p.requests.length) seen.push(await p.answer());
  const ops = Object.groupBy(seen.flatMap(b => b.ops.map(o => ({ ...o, board: b.board }))), o => o.board);
  assert.deepEqual(ops.reterminal.map(o => [o.op, o.down]), [["button", true], ["touch", false], ["button", false]]);
  assert.equal(ops.amoled18, undefined);
});

test("losing the window, or a restart under the finger, lets go once", async () => {
  const p = open();
  await p.answer();
  p.finger("down", 1, 1);
  await p.answer();
  p.world.onblur();
  p.finger("up", 1, 1);
  assert.deepEqual((await p.answer()).ops.map(o => o.down), [false]);
  p.finger("down", 1, 1);
  p.boots.reterminal = 2;
  await p.answer();
  assert.deepEqual((await p.answer()).ops.map(o => o.down), [false]);
});

test("the controls follow the device, not the last board shown", async () => {
  const p = open();
  await p.answer({ link: false, fixture: 1000, state: { card_id: "c", rotation: 0, inputs: {}, faults: ["alloc"] } });
  assert.deepEqual([p.get("link").getAttribute("aria-pressed"), p.get("fixture").value, p.get("armed").textContent], ["false", 1000, "Armed: alloc"]);
  p.board("fnk0104s");
  await p.answer();
  assert.deepEqual([p.get("link").getAttribute("aria-pressed"), p.get("fixture").value, p.get("armed").textContent], ["true", 440, "No faults armed."]);
});

async function listening(p) {
  await p.answer();
  p.get("mic").onclick();
  const s = p.stream();
  p.permissions.shift().yes(s);
  await settle();
  return s;
}

test("the microphone is off until asked for, and off drops what is queued", async () => {
  const p = open();
  const s = await listening(p);
  p.say();                           // while the request that says "on" is in flight
  assert.deepEqual(kinds(await p.answer({ mic_on: true })), ["mic_host"]);
  const late = p.sources[0].onaudioprocess;
  p.get("mic").onclick();
  late({ inputBuffer: { getChannelData: () => new Float32Array(1024) } });
  assert.equal(s.t.stopped, true);
  const { ops } = await p.answer();
  assert.deepEqual(ops.map(o => [o.op, o.on]), [["mic_host", false]]);
  assert.equal(p.get("mic").getAttribute("aria-pressed"), "false");
});

for (const [what, act] of [["off", p => p.get("mic").onclick()], ["a board switch", p => p.board("fnk0104s")],
  ["a power cycle", p => p.get("reboot").onclick()], ["factory state", p => p.get("wipe").onclick()]]) {
  test(`permission that arrives after ${what} is not used`, async () => {
    const p = open();
    await p.answer();
    p.get("mic").onclick();
    act(p);
    const s = p.stream();
    p.permissions.shift().yes(s);
    await settle();
    assert.equal(s.t.stopped, true);
    assert.equal(p.sources.length, 0);
    const seen = [];
    while (p.requests.length) seen.push(...kinds(await p.answer()));
    assert.ok(!seen.some(k => k.startsWith("mic")), seen);
    assert.equal(p.get("mic").getAttribute("aria-pressed"), "false");
  });
  test(`${what} ends a microphone that is on`, async () => {
    const p = open();
    const s = await listening(p);
    await p.answer({ mic_on: true });
    p.say();
    act(p);
    assert.equal(s.t.stopped, true);
    const seen = [];
    while (p.requests.length) seen.push(await p.answer());
    const mic = seen.flatMap(b => b.ops.filter(o => o.op.startsWith("mic")).map(o => [b.board, o.op, o.on]));
    assert.deepEqual(mic, [["reterminal", "mic_host", false]]);
  });
}

test("a second permission is not ended by news of the first", async () => {
  const p = open();
  await listening(p);
  await p.answer({ mic_on: true });
  p.get("mic").onclick();            // off, sent at once
  p.get("mic").onclick();            // and on again, waiting for permission
  await p.answer({ mic_on: false });
  assert.equal(p.get("mic").getAttribute("aria-pressed"), "true");
});
