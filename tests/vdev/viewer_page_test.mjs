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

function open() {
  const elements = {}, requests = [], sources = [], permissions = [], images = [], contexts = [];
  let now = 1000;
  const get = id => elements[id] ??= new Element(id);
  class AudioContext {
    constructor() { this.fails("AudioContext"); this.closed = false; this.destination = {}; contexts.push(this); }
    fails(at) { if (p.broken === at) throw new Error("no " + at); }
    createScriptProcessor() { this.fails("ScriptProcessor"); const s = { connect: () => this.fails("output") }; sources.push(s); return s; }
    createMediaStreamSource() { this.fails("source"); return { connect: () => this.fails("input") }; }
    resume() {}
    close() { this.closed = true; }
  }
  const world = {
    document: { getElementById: get, createElement: () => new Element() },
    location: { hash: "" }, performance: { timeOrigin: 0, now: () => now },
    navigator: { mediaDevices: { getUserMedia: () => new Promise((yes, no) => permissions.push({ yes, no })) } },
    fetch: (_, o) => new Promise((answer, fail) => requests.push({ fail, body: JSON.parse(o.body), answer: d => answer({ ok: true, json: async () => d }) })),
    AudioContext, Image: class { constructor() { images.push(this); } set src(s) { this.data = s; if (!p.slow) setImmediate(() => this.onload()); } get src() { return this.data; } }, Option: class extends Element {}, addEventListener: (k, f) => { world["on" + k] = f; },
    setInterval: () => 0, setTimeout: f => { setImmediate(f); }, btoa, atob, console,
  };
  const boots = { reterminal: 1, fnk0104s: 1, amoled18: 1 };
  const p = {
    get, requests, sources, permissions, images, contexts, boots, world, slow: false, broken: "",
    pass: ms => { now += ms; },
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
const kinds = body => body.ops.map(o => o.op);

test("an action goes to the board it was made on, though a poll was in flight", async () => {
  const p = open();
  await p.answer();
  p.world.tick();                    // held
  p.verb("page settings");
  p.board("fnk0104s");
  assert.deepEqual((await p.answer()).ops, []);
  const left = await p.answer();
  await p.poll();
  p.verb("status");
  const shown = await p.answer();
  assert.deepEqual([left.board, left.view, left.ops.map(o => o.text)], ["reterminal", false, ["page settings"]]);
  assert.deepEqual([shown.board, shown.view, shown.ops.map(o => o.text)], ["fnk0104s", true, ["status"]]);
});

test("a held poll keeps both edges, their order and their times", async () => {
  const p = open();
  await p.answer();
  p.world.tick();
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

for (const part of ["AudioContext", "ScriptProcessor", "source", "input", "output"]) {
  test(`a microphone whose ${part} fails is given back`, async () => {
    const p = open();
    p.broken = part;
    const s = await listening(p);
    assert.deepEqual([s.t.stopped, p.contexts.map(c => c.closed)], [true, part === "AudioContext" ? [] : [true]]);
    assert.equal(p.get("mic").getAttribute("aria-pressed"), "false");
    assert.equal(p.get("snd").textContent, `Microphone not available: no ${part}`);
    if (p.sources.length) p.say();
    const { ops, holding } = await p.poll();
    assert.deepEqual([ops, holding], [[], {}]);   // the device never hears of it
    // Once it works again, so does the button.
    p.broken = "";
    p.get("mic").onclick();
    const again = p.stream();
    p.permissions.shift().yes(again);
    await settle();
    assert.deepEqual((await p.answer({ mic_on: true })).ops.map(o => [o.op, o.on]), [["mic_host", true]]);
    assert.deepEqual([again.t.stopped, p.contexts.at(-1).closed, p.get("mic").getAttribute("aria-pressed")], [false, false, "true"]);
    p.get("mic").onclick();
    assert.deepEqual([again.t.stopped, p.contexts.at(-1).closed], [true, true]);
  });
}

test("sound that cannot start does not read as on", async () => {
  const p = open();
  await p.answer();
  p.broken = "AudioContext";
  p.get("play").onclick();
  assert.notEqual(p.get("play").getAttribute("aria-pressed"), "true");
  assert.match(p.get("snd").textContent, /^Sound not available/);
  assert.equal((await p.poll()).sound, false);
  p.broken = "";
  p.get("play").onclick();
  assert.equal(p.get("play").getAttribute("aria-pressed"), "true");
  assert.equal((await p.poll()).sound, true);
});

// ---- a request that fails ----
test("a PWR press is claimed until it ends, and a lost end of it is reported", async () => {
  const p = open();
  p.board("amoled18");
  await p.answer();
  await p.poll();
  const pwr = p.button(1);
  pwr.onpointerdown({ pointerId: 1 });
  const down = await p.answer();
  assert.deepEqual([down.ops.map(o => [o.name, o.down]), { ...down.holding }], [[["pwr", true]], { pwr: down.ops[0].id }]);
  p.pass(1300);
  pwr.onpointerup({ pointerId: 1 });
  const gone = await p.fail();
  assert.deepEqual([gone.ops.map(o => [o.id, o.down, o.at - down.ops[0].at]), gone.holding], [[[down.ops[0].id, false, 1300]], {}]);
  const next = await p.poll();
  assert.deepEqual([next.ops, next.holding, next.lost], [[], {}, gone.ops[0].at]);
  assert.match(p.get("error").textContent, /^Your last action may not have reached/);
  // Refused: the end of that press does not take the explanation away.
  pwr.onpointerdown({ pointerId: 1 });
  await p.answer({ refused: "taken" });
  pwr.onpointerup({ pointerId: 1 });
  await p.answer();
  assert.equal(p.get("error").textContent, "taken");
});

test("a release that went missing is made good, and nothing is sent twice", async () => {
  for (const [press, release] of [
    [p => p.finger("down", 10, 20), p => p.finger("up", 10, 20)],
    [p => p.button(0).onpointerdown({ pointerId: 1 }), p => p.button(0).onpointerup({ pointerId: 1 })]]) {
    const p = open();
    await p.answer();
    press(p);
    const down = await p.answer(), [name] = Object.keys(down.holding);
    assert.equal(down.holding[name], down.ops[0].id);
    p.pass(80);
    release(p);
    const gone = await p.fail();
    assert.deepEqual([gone.ops.map(o => o.down), gone.holding], [[false], {}]);
    p.pass(500);
    // The device may or may not have heard it: the page says what is true now, and since when.
    const next = await p.poll();
    assert.deepEqual([next.ops, next.holding, next.lost], [[], {}, gone.ops[0].at]);
    assert.ok(next.request > gone.request);
    assert.equal((await p.poll()).lost, undefined);
  }
});

test("a press still held is still claimed after a failure", async () => {
  const p = open();
  await p.answer();
  p.button(0).onpointerdown({ pointerId: 1 });
  const { ops: [{ id }] } = await p.answer();
  p.world.tick();
  await p.fail();
  assert.deepEqual({ ...(await p.poll()).holding }, { ok: id });
});

test("the board left behind is told again, whatever is on screen", async () => {
  const p = open();
  await p.answer();
  p.finger("down", 10, 20);
  await p.answer();
  p.board("fnk0104s");               // lifts the finger, on the reTerminal
  const gone = await p.fail();
  assert.deepEqual([gone.board, gone.ops.map(o => o.down)], ["reterminal", [false]]);
  const next = await p.poll();
  assert.deepEqual([next.board, next.view, next.holding, next.lost], ["reterminal", false, {}, gone.ops[0].at]);
  assert.equal((await p.poll()).board, "fnk0104s");
});

test("microphone off is made good after a failure", async () => {
  const p = open();
  const s = await listening(p);
  const { holding, ops: [on] } = await p.answer({ mic_on: true });
  assert.deepEqual({ ...holding }, { mic: on.id });
  p.get("mic").onclick();
  assert.equal(s.t.stopped, true);
  const gone = await p.fail();
  const next = await p.poll({ mic_on: false });
  assert.deepEqual([next.ops, next.holding, next.lost], [[], {}, gone.ops[0].at]);
});

test("a microphone the device never heard about does not read as on", async () => {
  for (const reached of [false, true]) {
    const p = open();
    const s = await listening(p);
    await p.fail();                  // the request that said "on"
    await p.poll({ mic_on: reached });
    assert.equal(p.get("mic").getAttribute("aria-pressed"), String(reached));
    assert.equal(s.t.stopped, !reached);
  }
});

test("verbs and restarts are not repeated, and the page says so", async () => {
  const p = open();
  await p.answer();
  for (const act of [() => p.verb("page settings"), () => p.get("reboot").onclick()]) {
    act();
    assert.equal((await p.fail()).ops.length, 1);
    assert.match(p.get("error").textContent, /not answering.*may not have reached/);
    assert.deepEqual((await p.poll()).ops, []);
    assert.match(p.get("error").textContent, /^Your last action may not have reached/);
  }
  p.verb("status");
  await p.answer();
  assert.equal(p.get("error").textContent, "");
  p.verb("status");
  await p.fail();
  assert.doesNotMatch(p.get("reply").textContent, /Sent/);
  p.board("fnk0104s");               // whatever was said about the old board goes with it
  assert.deepEqual([p.get("error").textContent, p.get("tele").children.length], ["", 0]);
});

test("after a lost change the controls show the device's own state", async () => {
  const p = open();
  await p.answer();
  p.get("link").onclick();
  assert.equal(p.get("link").getAttribute("aria-pressed"), "false");
  await p.fail();
  await p.poll({ link: true });
  assert.equal(p.get("link").getAttribute("aria-pressed"), "true");
});

// ---- whose controls, whose picture ----
test("nothing on the old board's screen works while the next one is starting", async () => {
  const p = open();
  await p.answer();
  const up = p.button(1), battery = p.get("inputs").children[0].children[0];
  p.board("fnk0104s");               // its first answer is held
  up.onpointerdown({ pointerId: 1 });
  up.onpointerup({ pointerId: 1 });
  p.finger("down", 700, 400);
  p.finger("up", 700, 400);
  battery.oninput();
  for (const id of ["link", "arm", "clear"]) p.get(id).onclick();
  p.get("fixture").onchange({ target: { value: "0" } });
  assert.deepEqual([p.get("glass").inert, p.get("buttons").inert, p.get("link").disabled], [true, true, true]);
  await p.answer();
  assert.deepEqual([p.get("glass").inert, p.get("buttons").inert, p.get("link").disabled], [false, false, false]);
  assert.deepEqual((await p.poll()).ops, []);
  // The normal control: the board that is on screen now.
  p.finger("down", 10, 20);
  p.button(0).onpointerdown({ pointerId: 2 });
  const sent = [await p.answer(), await p.answer()];
  assert.deepEqual(sent.map(b => [b.board, b.ops[0].op]), [["fnk0104s", "touch"], ["fnk0104s", "button"]]);
});

test("the glass takes no touch until its own picture is on it", async () => {
  const p = open();
  p.slow = true;
  await p.answer();
  p.finger("down", 10, 20);
  p.finger("up", 10, 20);
  assert.deepEqual([p.requests.length, (await p.poll()).frame], [0, ""]);
  p.images[0].onload();
  p.finger("down", 10, 20);
  assert.deepEqual(kinds(await p.answer()), ["touch"]);
  p.finger("up", 10, 20);
  await p.answer();
  p.boots.reterminal = 2;            // the device restarts by itself
  await p.poll({ state: null });     // and is still drawing: the old picture stays, for looking at
  p.finger("down", 10, 20);
  assert.deepEqual([p.get("glass").inert, p.requests.length], [true, 0]);
  await p.poll({ frame: "splash" });
  p.finger("down", 10, 20);
  assert.equal(p.requests.length, 0);
  p.images.at(-1).onload();
  p.finger("down", 10, 20);
  assert.deepEqual(kinds(await p.answer({ frame: "splash" })), ["touch"]);
});

test("a picture from before a restart or a switch is not painted after it", async () => {
  for (const act of [p => { p.boots.reterminal = 2; }, p => p.board("fnk0104s"), p => p.get("reboot").onclick()]) {
    const p = open();
    p.slow = true;
    await p.answer({ frame: "before" });
    act(p);
    if (!p.requests.length) p.world.tick();
    await p.answer({ frame: "after" });
    p.images[0].onload();
    assert.equal(p.get("glass").shows, undefined);
    p.images[1].onload();
    assert.equal(p.get("glass").shows, "after");
  }
});

test("an answer from before a restart does not bring the old device back", async () => {
  const p = open();
  await p.answer();
  p.world.tick();
  p.get("reboot").onclick();         // while a poll is in flight
  await p.answer();
  assert.equal(p.get("glass").inert, true);
  p.boots.reterminal = 2;
  assert.deepEqual(kinds(await p.answer()), ["reboot"]);
  assert.equal(p.get("glass").inert, false);
});

test("pictures that decode in the wrong order leave the newest, and the claim matches", async () => {
  const p = open();
  p.slow = true;
  await p.answer({ frame: "older" });
  await p.poll({ frame: "newer" });
  p.images[1].onload();
  p.images[0].onload();
  assert.equal(p.get("glass").shows, "newer");
  assert.equal((await p.poll({ frame: "newer" })).frame, "newer");
  // In order: both are painted.
  await p.poll({ frame: "third" });
  p.images.at(-1).onload();
  assert.deepEqual([p.get("glass").shows, (await p.poll({ frame: "third" })).frame], ["third", "third"]);
  // One that never decodes is not claimed, so the device sends it again.
  await p.poll({ frame: "broken" });
  p.images.at(-1).onerror();
  assert.equal((await p.poll({ frame: "broken" })).frame, "third");
  p.images.at(-1).onload();
  assert.equal(p.get("glass").shows, "broken");
});

test("a picture the device has already taken back does not land late", async () => {
  const p = open();
  await p.answer({ frame: "home" });
  p.slow = true;
  await p.poll({ frame: "flash" });
  await p.poll({ frame: "home" });
  p.images.at(-1).onload();
  assert.equal(p.get("glass").shows, "home");
});

// ---- the device restarts, and this page did not ask for it ----
test("every action names the boot it was made for", async () => {
  const p = open();
  p.boots.reterminal = "one";
  p.verb("status");                  // nothing is known of the device yet
  p.get("mic").onclick();
  assert.deepEqual([p.get("say").disabled, p.get("mic").disabled, p.permissions.length], [true, true, 0]);
  assert.deepEqual((await p.answer()).ops, []);
  assert.deepEqual([p.get("say").disabled, p.get("mic").disabled, p.requests.length], [false, false, 0]);
  p.world.tick();                    // held, while the device restarts
  const battery = p.get("inputs").children[0].children[0];
  battery.oninput();
  p.get("link").onclick();
  p.get("arm").onclick();
  p.get("clear").onclick();
  p.get("fixture").onchange({ target: { value: "0" } });
  p.verb("status");
  p.get("wake").onclick();
  p.finger("down", 1, 1);
  p.finger("move", 2, 2);
  p.button(1).onpointerdown({ pointerId: 2 });
  p.boots.reterminal = "two";
  await p.answer();                  // now the page knows
  const { ops } = await p.answer({ refused: "too late" });
  assert.deepEqual(ops.map(o => [o.op, o.boot]), ["set", "link", "fault", "clear_faults", "mic_fixture", "verb", "wake", "touch", "touch", "button", "touch", "button"].map(op => [op, "one"]));
  assert.deepEqual(ops.filter(o => o.op === "touch").map(o => [o.down, o.move]), [[true, undefined], [true, true], [false, undefined]]);
  assert.equal(p.get("error").textContent, "too late");
  assert.doesNotMatch(p.get("reply").textContent, /Sent/);
  assert.deepEqual((await p.poll()).ops, []);
  assert.equal(p.get("error").textContent, "too late");
  p.verb("status");
  assert.deepEqual((await p.answer()).ops.map(o => [o.op, o.boot]), [["verb", "two"]]);
  assert.equal(p.get("error").textContent, "");
});

test("a refused press is explained until the next action", async () => {
  const p = open();
  await p.answer();
  p.finger("down", 1, 1);
  await p.answer({ refused: "taken" });
  p.finger("move", 2, 2);
  await p.answer();
  p.finger("up", 2, 2);
  await p.answer();
  assert.equal(p.get("error").textContent, "taken");
  p.finger("down", 1, 1);
  await p.answer();
  assert.equal(p.get("error").textContent, "");
});

test("a restart nobody here asked for ends the microphone, given or being asked for", async () => {
  // Whatever the answer says about it, and also while the new boot has no picture yet.
  for (const news of [{ mic_on: true }, { mic_on: false }, { mic_on: true, state: null, asleep: null }]) {
    const p = open();
    const s = await listening(p);
    await p.answer({ mic_on: true });
    p.say();
    p.boots.reterminal = 2;
    const said = await p.poll(news);
    assert.deepEqual(said.ops.map(o => [o.op, o.id]), [["mic", said.holding.mic]]);
    assert.deepEqual([s.t.stopped, p.get("mic").getAttribute("aria-pressed")], [true, "false"]);
    assert.match(p.get("snd").textContent, /restarted/);
    p.say();
    assert.ok(!(await p.answer()).ops.some(o => o.op === "mic" || o.on));
    // Asking again works, for the new boot.
    p.get("mic").onclick();
    p.permissions.shift().yes(p.stream());
    await settle();
    assert.deepEqual((await p.answer({ mic_on: true })).ops.map(o => [o.op, o.on, o.boot]), [["mic_host", true, 2]]);
    assert.equal(p.get("mic").getAttribute("aria-pressed"), "true");
  }
  for (const late of ["yes", "no"]) {
    const p = open();
    await p.answer();
    p.get("mic").onclick();
    p.boots.reterminal = 2;
    await p.poll();
    const s = p.stream();
    p.permissions.shift()[late](late === "yes" ? s : new Error("denied"));
    await settle();
    assert.deepEqual([s.t.stopped, p.sources.length, p.requests.length], [late === "yes", 0, 0]);
    assert.match(p.get("snd").textContent, /restarted/);
  }
  // Permission that beats the news of the restart names the boot it was asked for.
  const p = open();
  await p.answer();
  p.world.tick();
  p.get("mic").onclick();
  p.permissions.shift().yes(p.stream());
  await settle();
  p.boots.reterminal = 2;
  await p.answer();
  assert.deepEqual((await p.answer()).ops.map(o => [o.on, o.boot]), [[true, 1], [false, 1]]);
});

// ---- what a long session holds ----
test("the log and the waiting microphone sound are bounded", async () => {
  const p = open();
  const log = (from, n) => Array.from({ length: n }, (_, i) => ({ event: "log", t_us: 0, level: "I", tag: "t", msg: `m${from + i}` }));
  await p.answer({ events: log(0, 500) });
  await p.poll({ events: log(500, 500) });
  assert.equal(p.get("log").childNodes.length, 600);
  assert.match(p.get("log").childNodes.at(-1).data, /m999/);
  p.get("mic").onclick();
  p.permissions.shift().yes(p.stream());
  await settle();
  await p.answer({ mic_on: true });
  p.world.tick();                    // held up
  for (let i = 0; i < 500; ++i) p.say();
  await p.answer({ mic_on: true });
  assert.equal(kinds(await p.poll({ mic_on: true })).length, 32);
});
