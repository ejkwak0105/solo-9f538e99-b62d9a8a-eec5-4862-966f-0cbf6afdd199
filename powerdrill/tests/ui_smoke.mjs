// UI smoke test: loads the real page in jsdom against live services and drives
// the actual buttons.  Run with: node powerdrill/tests/ui_smoke.mjs <web_url>
// jsdom is a dev-only dependency (npm i jsdom); resolve it from either a local
// node_modules or JSDOM_PATH.
const jsdomPath = process.env.JSDOM_PATH || "jsdom";
const { JSDOM } = await import(jsdomPath);

const base = process.argv[2] || "http://127.0.0.1:8100";
const results = [];
const ok = (name) => { results.push(`PASS ${name}`); console.log(`PASS ${name}`); };
const fail = (name, detail) => { results.push(`FAIL ${name}: ${detail}`); console.log(`FAIL ${name}: ${detail}`); };
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
process.on("unhandledRejection", (e) => console.log("UNHANDLED:", e && e.message || e));

function assert(cond, name, detail = "") {
  if (cond) ok(name); else fail(name, detail);
}

// always begin from a clean drill
await fetch(`${base}/api/reset`, { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
const html = await (await fetch(`${base}/`)).text();
const dom = new JSDOM(html.replace(/<script>[\s\S]*?<\/script>/, "<script>window.__deferred=1</script>"), {
  url: base + "/",
  runScripts: "dangerously",
  pretendToBeVisual: true,
});
const { window } = dom;
window.fetch = (url, opt) => fetch(new URL(url, base), opt);
window.alert = () => {};
window.addEventListener("error", (e) => console.log("WINDOW ERROR:", e.message));


// Re-inject the page script now that fetch exists on the window.
const scriptBody = html.match(/<script>([\s\S]*?)<\/script>/)[1];
window.eval(scriptBody);
await sleep(900);

const doc = window.document;
const $ = (id) => doc.getElementById(id);
const click = (el) => el.dispatchEvent(new window.MouseEvent("click", { bubbles: true }));
const setVal = (el, v) => { el.value = String(v); el.dispatchEvent(new window.Event("input", { bubbles: true })); };

assert($("hostRows").children.length === 2, "默认两行主机");
assert($("startBtn").disabled === true, "未配置时合闸按钮禁用");

// configure three hosts via the form
while ($("hostRows").children.length < 3) click($("addHost"));
const rows = [...$("hostRows").children];
const cfg = [
  { n: "web-1", s: 900, sec: 6, st: 250 },
  { n: "web-2", s: 800, sec: 5, st: 220 },
  { n: "db-1", s: 700, sec: 8, st: 300 },
];
rows.forEach((tr, i) => {
  setVal(tr.querySelector(".h-name"), cfg[i].n);
  setVal(tr.querySelector(".h-start"), cfg[i].s);
  setVal(tr.querySelector(".h-secs"), cfg[i].sec);
  setVal(tr.querySelector(".h-steady"), cfg[i].st);
});
setVal($("capW"), 2400);
setVal($("deadline"), 40);
click($("configureBtn"));
for (let i = 0; i < 40; i++) {
  await sleep(100);
  if (!$("startBtn").disabled) break;
}

assert($("startBtn").disabled === false,
  "配置后合闸按钮可用", `disabled=${$("startBtn").disabled} banner=${$("banner").textContent}`);
assert($("hostState").textContent.includes("web-1"), "主机表渲染");
assert($("statusPill").textContent.includes("未合闸"), "状态显示未合闸");

// pre-close HTTP request must be rejected locally
click($("reqAllBtn"));
await sleep(400);
assert($("reqLog").textContent.includes("否"), "未就绪时试请求未转发");

// start
click($("startBtn"));
for (let i = 0; i < 30; i++) {
  await sleep(100);
  if ($("banner").textContent.includes("已合闸")) break;
}
for (let i = 0; i < 30; i++) {
  await sleep(100);
  if (!$("stepBtn").disabled) break;
}
assert($("banner").textContent.includes("已合闸"), "合闸成功横幅");
assert($("planHint").textContent.includes("排程可行"), "排程可行提示");
assert($("stepBtn").disabled === false, "合闸后可推进时钟",
  `disabled=${$("stepBtn").disabled}`);

// step to completion one second at a time
for (let i = 0; i < 20; i++) {
  if ($("hostState").textContent.includes("已就绪") &&
      !$("hostState").textContent.includes("启动中")) break;
  click($("stepBtn"));
  await sleep(250);
}
assert($("hostState").textContent.includes("已就绪"), "主机推进到已就绪");
const loadTxt = $("loadTxt").textContent;
assert(loadTxt.includes("/ 2400 W"), "负载显示带上限", loadTxt);
assert($("peakTxt").textContent.includes("W @"), "峰值显示", $("peakTxt").textContent);

// real HTTP test request to everyone
click($("reqAllBtn"));
await sleep(700);
assert($("banner").textContent.includes("成功"), "试请求成功横幅", $("banner").textContent);
assert($("reqLog").textContent.includes("成功"), "请求日志含成功");
assert($("simRefused").textContent === "0", "配电端无拒绝", $("simRefused").textContent);
assert($("simPeak").textContent.includes("W @"), "配电实测峰值显示", $("simPeak").textContent);

// --- scenario 2: make a host late through the UI, verify ready time moves ---
await fetch(`${base}/api/reset`, { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
const twoHosts = [
  { n: "x-1", s: 900, sec: 6, st: 250 },
  { n: "y-1", s: 800, sec: 5, st: 220 },
];
while ($("hostRows").children.length > 2) $("hostRows").children[2].querySelector(".rm").click();
[...$("hostRows").children].forEach((tr, i) => {
  setVal(tr.querySelector(".h-name"), twoHosts[i].n);
  setVal(tr.querySelector(".h-start"), twoHosts[i].s);
  setVal(tr.querySelector(".h-secs"), twoHosts[i].sec);
  setVal(tr.querySelector(".h-steady"), twoHosts[i].st);
});
setVal($("capW"), 2400);
setVal($("deadline"), 45);
click($("configureBtn"));
for (let i = 0; i < 40 && $("startBtn").disabled; i++) await sleep(100);
click($("startBtn"));
for (let i = 0; i < 40 && $("stepBtn").disabled; i++) await sleep(100);
click($("stepBtn"));
await sleep(400);
// Make sure the host list has finished re-rendering (delay buttons appear)
// before grabbing the button: a stale node would be detached from the DOM.
for (let i = 0; i < 40; i++) {
  await sleep(100);
  if ([...doc.querySelectorAll("#hostState button")].some(b => b.textContent === "+3s" && !b.disabled)) break;
}
const findDelay = () => [...doc.querySelectorAll("#hostState button")]
  .find(b => b.textContent === "+3s" && !b.disabled);
assert(!!findDelay(), "启动中主机有延迟按钮");
findDelay().click();
for (let i = 0; i < 40; i++) {
  await sleep(100);
  if ($("banner").textContent.includes("延迟")) break;
}

assert($("banner").textContent.includes("延迟"), "延迟操作有反馈", $("banner").textContent);
assert($("hostState").textContent.includes("启动延长") ||
       $("hostState").textContent.includes("实际启动"), "延迟后启动时长更新");

// run to completion and make a real request
for (let i = 0; i < 50; i++) {
  if (!$("hostState").textContent.includes("启动中") &&
      !$("hostState").textContent.includes("探活中")) break;
  click($("stepBtn"));
  await sleep(200);
}
click($("reqAllBtn"));
await sleep(600);
assert($("reqLog").textContent.includes("成功"), "延迟后接单成功");

// --- scenario 3: infeasible config blocks the breaker ---
await fetch(`${base}/api/reset`, { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
[...$("hostRows").children].forEach((tr, i) => {
  setVal(tr.querySelector(".h-name"), `z-${i + 1}`);
  setVal(tr.querySelector(".h-start"), 5000);
  setVal(tr.querySelector(".h-secs"), 5);
  setVal(tr.querySelector(".h-steady"), 100);
});
setVal($("capW"), 3000);
setVal($("deadline"), 30);
click($("configureBtn"));
for (let i = 0; i < 40 && $("startBtn").disabled; i++) await sleep(100);
click($("startBtn"));
for (let i = 0; i < 40; i++) {
  await sleep(100);
  if ($("banner").textContent.includes("无解")) break;
}
assert($("banner").textContent.includes("无解"), "无解时不显示已合闸", $("banner").textContent);
assert($("statusPill").textContent.includes("未合闸") ||
       $("statusPill").textContent.includes("排程无解"), "状态仍为未合闸",
       $("statusPill").textContent);
assert($("stepBtn").disabled === true, "无解时不能推进时钟");

// --- scenario 4: delayed-trip protection, load jobs, trip + fast-forward ---
await fetch(`${base}/api/reset`, { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
while ($("hostRows").children.length > 2) $("hostRows").children[2].querySelector(".rm").click();
[...$("hostRows").children].forEach((tr, i) => {
  setVal(tr.querySelector(".h-name"), `p-${i + 1}`);
  setVal(tr.querySelector(".h-start"), 900);
  setVal(tr.querySelector(".h-secs"), 4);
  setVal(tr.querySelector(".h-steady"), 250);
});
setVal($("capW"), 3000);
setVal($("deadline"), 40);
click($("configureBtn"));
for (let i = 0; i < 40 && $("startBtn").disabled; i++) await sleep(100);
click($("startBtn"));
for (let i = 0; i < 40 && $("stepBtn").disabled; i++) await sleep(100);
// run every host to ready
for (let i = 0; i < 12; i++) {
  if ($("hostState").textContent.includes("待上电") === false &&
      !$("hostState").textContent.includes("启动中") &&
      !$("hostState").textContent.includes("探活中")) break;
  click($("stepBtn"));
  await sleep(200);
}
assert($("armBtn").disabled === false, "全部就绪后可开启保护", `disabled=${$("armBtn").disabled}`);
setVal($("overloadW"), 600);   // base steady = 250+250 = 500; threshold 600
setVal($("tripDelay"), 2);
click($("armBtn"));
for (let i = 0; i < 40; i++) {
  await sleep(100);
  if ($("armState").textContent.includes("开启中")) break;
}
assert($("armState").textContent.includes("开启中"), "保护状态显示开启中", $("armState").textContent);
assert($("armBtn").disabled === true, "开启后按钮禁用");

// a load job over the rack cap is refused (500 + 3000 > 3000)
const loadRow0 = $("loadRows").children[0];
setVal(loadRow0.querySelector(".load-extra"), 3000);
setVal(loadRow0.querySelector(".load-dur"), 3);
loadRow0.querySelector("button").click();
for (let i = 0; i < 40; i++) {
  await sleep(100);
  if ($("banner").textContent.includes("拒收")) break;
}
assert($("banner").textContent.includes("拒收"), "超上限带载被拒收", $("banner").textContent);

// one active job per host: send a valid load then a second to the same host
setVal(loadRow0.querySelector(".load-extra"), 200);  // 500+200=700 > 600 overload
setVal(loadRow0.querySelector(".load-dur"), 6);
loadRow0.querySelector("button").click();
for (let i = 0; i < 40; i++) {
  await sleep(100);
  if ($("jobLog").textContent.includes("带载中")) break;
}
assert($("jobLog").textContent.includes("带载中"), "带载作业进入日志");
// The row re-rendered after the accepted job; re-query before asserting.
const freshRow0 = $("loadRows").children[0];
assert(freshRow0.querySelector("button").disabled === true,
  "同主机第二笔被禁用（同时一笔）", freshRow0.querySelector("button").disabled);

// trip: overload 700 > 600, delay 2 -> two ticks after the landing second
const before = (await (await fetch(`${base}/api/state`)).json()).now;
click($("stepBtn")); await sleep(250);
click($("stepBtn")); await sleep(250);
const trippedState = await (await fetch(`${base}/api/state`)).json();
assert(trippedState.tripped === true, "逐秒推进后整柜跳闸", JSON.stringify(trippedState.tripped));
assert($("tripPill").style.display !== "none", "页面显示跳闸徽标");
assert($("jobLog").textContent.includes("已中断"), "在途带载记中断", $("jobLog").textContent);
assert(trippedState.now === trippedState.tripped_at, "时钟停在跳闸秒");

// fast-forward after the trip cannot move the clock
setVal($("ffSecs"), before + 50);
click($("ffBtn"));
await sleep(400);
const frozen = await (await fetch(`${base}/api/state`)).json();
assert(frozen.now === trippedState.tripped_at, "跳闸后快进不移动时钟");
assert($("ffHint").textContent.includes("跳闸秒"), "快进提示停在跳闸秒");

// peak and per-job results still viewable after the trip
assert($("armPeakTxt").textContent.includes("W @"), "保护期峰值仍可查看", $("armPeakTxt").textContent);
assert($("jobLog").textContent.includes("#1"), "每笔带载结果仍可查看");

// console errors?
const fatal = results.filter(r => r.startsWith("FAIL"));
console.log(`\n${results.length - fatal.length}/${results.length} UI checks passed`);
try { window.close(); } catch (e) {}
process.exit(fatal.length ? 1 : 0);
