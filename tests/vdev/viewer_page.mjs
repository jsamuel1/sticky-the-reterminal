// tools/vdev/viewer.html's own script on a stub page. viewer_page_test.mjs answers
// its requests by hand. Run directly, it plays gestures against a real server:
//
//   node viewer_page.mjs http://127.0.0.1:PORT BOARD '[["PWR", "pointerdown", {"pointerId": 1}], ["pass", 80], ...]'
//
// Each step is a time to let pass, in ms, or an event for a button (by its text),
// "glass" or "window".
import { readFileSync } from "node:fs";
import vm from "node:vm";

const html = readFileSync(new URL("../../tools/vdev/viewer.html", import.meta.url), "utf8");
const script = html.match(/<script>([^]*)<\/script>/)[1];
export const settle = async () => { for (let i = 0; i < 20; ++i) await new Promise(setImmediate); };

class Element {
  constructor(id = "") { this.id = id; this.attributes = {}; this.children = []; this.childNodes = []; this.textContent = ""; this.width = 320; this.height = 480; }
  get firstChild() { return this.childNodes[0]; }
  setAttribute(k, v) { this.attributes[k] = String(v); }
  getAttribute(k) { return this.attributes[k]; }
  append(...c) {
    this.children.push(...c.filter(x => x instanceof Element));
    this.childNodes.push(...c.map(data => ({ data, remove: () => this.childNodes.shift() })));
  }
  replaceChildren(...c) { this.children = c; }
  setPointerCapture() {}
  getContext() { return { drawImage: i => { this.shows = i.src.split(",").at(-1); } }; }
  getBoundingClientRect() { return { left: 0, top: 0, width: this.width, height: this.height }; }
}

export function open({ server, board = "" } = {}) {
  const elements = {}, requests = [], sources = [], permissions = [], images = [], contexts = [], nodes = [];
  let now = 1000, waiting = 0;
  const get = id => elements[id] ??= new Element(id);
  class AudioContext {
    constructor() { this.fails("AudioContext"); this.closed = false; this.began = now; this.destination = {}; contexts.push(this); }
    fails(at) { if (p.broken === at) throw new Error("no " + at); }
    createScriptProcessor() { this.fails("ScriptProcessor"); const s = { connect: () => this.fails("output") }; sources.push(s); return s; }
    createMediaStreamSource() { this.fails("source"); return { connect: () => this.fails("input") }; }
    get currentTime() { return (now - this.began) / 1000; }
    /** An output node, which sounds from `from` to `to`, on the page's clock. */
    node(more) {
      const at = s => this.began + s * 1000, n = { ctx: this, from: Infinity, to: Infinity, connect: x => x, ...more,
        start(s) { n.from = at(s); n.to = n.from + 1000 * (n.buffer?.duration ?? Infinity); }, stop(s) { n.to = at(s); } };
      nodes.push(n);
      return n;
    }
    createBuffer(_, length, rate) { return { duration: length / rate, getChannelData: () => new Float32Array(length) }; }
    createBufferSource() { return this.node(); }
    createOscillator() { return this.node({ frequency: {} }); }
    createGain() { return { gain: {}, connect: x => x }; }
    close() { this.closed = true; }
  }
  const world = {
    document: { getElementById: get, createElement: () => new Element() },
    location: { hash: "#" + board }, performance: { timeOrigin: 0, now: () => now },
    navigator: { mediaDevices: { getUserMedia: () => new Promise((yes, no) => permissions.push({ yes, no })) } },
    fetch: server ? async (path, o) => { ++waiting; try { return await fetch(server + path, o); } finally { --waiting; } }
      : (_, o) => new Promise((answer, fail) => requests.push({ fail, body: JSON.parse(o.body), answer: d => answer({ ok: true, json: async () => d }) })),
    AudioContext, Image: class { constructor() { images.push(this); } set src(s) { this.data = s; if (!p.slow) setImmediate(() => this.onload()); } get src() { return this.data; } }, Option: class extends Element {}, addEventListener: (k, f) => { world["on" + k] = f; },
    setInterval: () => 0, setTimeout: f => { setImmediate(f); }, btoa, atob, console,
  };
  const boots = { reterminal: 1, fnk0104s: 1, amoled18: 1 };
  const p = {
    get, requests, sources, permissions, images, contexts, nodes, boots, world, slow: false, broken: "",
    pass: ms => { now += ms; },
    /** What can be heard now or later: of a closed context, nothing. */
    audible: () => nodes.filter(n => !n.ctx.closed && n.to > now),
    /** Until a real server has answered everything. */
    async idle() { do { await new Promise(r => setTimeout(r, 5)); await settle(); } while (waiting); },
    /** Answer the request in flight as its board would, and return its body. */
    async answer(extra = {}) {
      const r = requests.shift();
      const eink = r.body.board === "reterminal";
      const frame = extra.frame ?? "home of " + r.body.board;
      r.answer({ seq: 9, events: [], error: "", frame, ...(r.body.view && r.body.frame !== frame ? { png: frame } : {}), boot: boots[r.body.board], mic_on: false, fixture: 440, link: true,
        info: { board: r.body.board, name: r.body.board, width: 320, height: 480, buttons: { ok: 0, ...(eink && { up: 1 }), ...(r.body.board === "amoled18" && { pwr: true }) }, caps: { eink } },
        state: { card_id: "c", rotation: 0, locked: false, inputs: {}, faults: [] }, ...extra });
      await settle();
      return r.body;
    },
    /** The request in flight fails: to the page, its fate at the server is unknown. */
    async fail() {
      const r = requests.shift();
      r.fail(new Error("gone"));
      await settle();
      return r.body;
    },
    /** The next poll of the page's timer, answered. */
    async poll(extra) { world.tick(); return p.answer(extra); },
    board: name => get("boards").children.find(b => b.textContent === name).onclick(),
    verb: text => get("verb").onsubmit({ preventDefault() {}, target: { v: { value: text } } }),
    button: i => get("buttons").children[i],
    finger: (kind, x, y, id = 1) => get("glass")["onpointer" + kind]({ type: "pointer" + kind, pointerId: id, clientX: x, clientY: y }),
    stream: () => { const t = { stopped: false, stop() { this.stopped = true; } }; return { t, getTracks: () => [t] }; },
    say: (n = 1) => sources.at(-n).onaudioprocess({ inputBuffer: { getChannelData: () => new Float32Array(1024).fill(.5) } }),
  };
  vm.runInNewContext(script, world);
  return p;
}

if (process.argv[1] === import.meta.filename) {
  const [server, board, steps] = process.argv.slice(2);
  const p = open({ server, board });
  do { await p.idle(); p.world.tick(); await p.idle(); } while (p.get("glass").inert || !p.get("glass").shows);
  for (const [on, what, event] of JSON.parse(steps)) {
    if (on === "pass") p.pass(what);
    else if (on === "window") p.world["on" + what]();
    else (on === "glass" ? p.get(on) : p.get("buttons").children.find(b => b.textContent === on))["on" + what]({ type: what, preventDefault() {}, ...event });
    p.world.tick();
    await p.idle();
  }
  if (p.get("error").textContent) throw new Error(p.get("error").textContent);
}
