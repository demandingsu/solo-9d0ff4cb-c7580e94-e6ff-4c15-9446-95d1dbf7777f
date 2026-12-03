/* 叫号页状态机的 DOM 级测试（jsdom）：
 * 覆盖慢网连续记分的四条关键路径——
 *   1. 两笔连续入账：点击即显示预计下一跳，回执前预填，确认后续交；
 *   2. 首笔被拒：丢弃预填并说明原因；
 *   3. 回执超时：暂停续交，流水核对（已入账）后自动续交预填笔；
 *   4. 回执超时：流水核对未入账则丢弃本地笔，按权威赛况恢复。
 *
 * 用法：node tests/test_board_ui.js
 * 依赖 jsdom（未安装时打印 SKIP 并退出 0）：npm install jsdom
 */

let JSDOM = null;
for (const p of [
  process.env.JSDOM_PATH,
  "../node_modules/jsdom",
  "/tmp/ui-test/node_modules/jsdom",
  "jsdom",
]) {
  if (!p) continue;
  try {
    JSDOM = require(p).JSDOM;
    break;
  } catch (e) { /* 尝试下一个 */ }
}
if (!JSDOM) {
  console.log("SKIP 未找到 jsdom，跳过页面状态机测试");
  process.exit(0);
}

const BOARD_PATH = require.resolve("../app/static/board.js");

let failures = 0;
function ok(cond, what) {
  if (cond) {
    console.log("PASS", what);
  } else {
    failures += 1;
    console.error("FAIL", what);
  }
}
const tick = (ms = 10) => new Promise((r) => setTimeout(r, ms));

/* ---------- 测试装置 ---------- */

const DOM_HTML = `<body>
<span id="seq-num"></span><span id="meet-num"></span><span id="call-badge"></span>
<div id="cur-name"></div><strong id="cur-height"></strong>
<div id="score-buttons">
  <button data-result="clear">过杆</button>
  <button data-result="fail">失败</button>
  <button data-result="pass">免跳</button>
</div>
<div id="call-error" style="display:none"></div>
<div id="call-info" style="display:none"></div>
<div id="call-warn" style="display:none">
  首笔回执未收到，已暂停续交。请到下方「试跳流水」核对本笔是否入账，
  再点 <button id="resync-btn">重新同步</button>（网络恢复后也会自动核对）。
</div>
<p id="queue-info"></p>
<div id="grid-lock-hint" style="display:none"></div>
<div id="grid-wrap"></div>
<div id="ledger-wrap"></div>
</body>`;

const ATHLETES = [
  { id: 1, name: "甲", ord: 0 },
  { id: 2, name: "乙", ord: 1 },
];
const HEIGHTS = [
  { id: 1, value: 120.0, ord: 0 },
  { id: 2, value: 125.0, ord: 1 },
];

function makeState(attempts, overrides = {}) {
  // 用被测的同一套纯函数推导出权威叫号（与服务端 state_json 同形）
  const { hjReplay } = require(BOARD_PATH);
  const rep = hjReplay(ATHLETES, HEIGHTS, attempts);
  return Object.assign(
    {
      ready: true,
      finished: rep.finished,
      meet_id: 1,
      seq: rep.seq,
      current: rep.current
        ? {
            athlete_id: rep.current.athlete_id,
            height_id: rep.current.height_id,
            athlete: ATHLETES.find((a) => a.id === rep.current.athlete_id).name,
            height: HEIGHTS.find((h) => h.id === rep.current.height_id).value,
          }
        : null,
      strike: rep.strike,
      alive: [...rep.alive].sort((a, b) => a - b),
      athletes: ATHLETES,
      heights: HEIGHTS,
      attempts,
    },
    overrides
  );
}

let fetchCalls = [];

function boot(state, receiptTimeoutMs = 80) {
  const dom = new JSDOM(DOM_HTML, { url: "http://localhost/", runScripts: "outside-only" });
  global.window = dom.window;
  global.document = dom.window.document;
  fetchCalls = [];
  global.fetch = (url, opts = {}) =>
    new Promise((resolve, reject) => {
      if (opts.signal) {
        opts.signal.addEventListener("abort", () =>
          reject(new DOMException("The operation was aborted.", "AbortError"))
        );
      }
      fetchCalls.push({ url, opts, resolve, reject });
    });
  global.setInterval = () => 0; // 轮询不在本测试驱动
  window.BOARD_BOOT = {
    state,
    labels: { clear: "过杆", fail: "失败", pass: "免跳" },
    scoreUrl: "/api/score",
    stateUrl: "/api/state",
    correctUrl: "/correct",
    receiptTimeoutMs,
  };
  delete require.cache[BOARD_PATH];
  require(BOARD_PATH);
  // jsdom 在构造后的下一个事件循环触发自己的 DOMContentLoaded，initBoard 随之启动
}

const $ = (id) => global.document.getElementById(id);
const click = (result) =>
  document.querySelector(`#score-buttons button[data-result="${result}"]`).click();
const buttonsDisabled = () =>
  [...document.querySelectorAll("#score-buttons button")].every((b) => b.disabled);
const respondJson = (call, body) =>
  call.resolve({
    json: () => Promise.resolve(body),
  });
const scoreCalls = () =>
  fetchCalls.filter((c) => c.url === "/api/score").map((c) => c);
const stateCalls = () =>
  fetchCalls.filter((c) => c.url === "/api/state").map((c) => c);
const payloadOf = (call) => JSON.parse(call.opts.body);

/* ---------- 场景 1：两笔连续入账 ---------- */

async function scenarioFastFollow() {
  boot(makeState([]));
  await tick(30);
  ok($("cur-name").textContent === "甲", "S1 初始叫号为甲");
  ok($("call-badge").textContent === "已确认", "S1 初始徽标为已确认");

  click("clear"); // 首笔：甲 h120 过杆
  await tick();
  ok(scoreCalls().length === 1, "S1 首笔已提交");
  const p1 = payloadOf(scoreCalls()[0]);
  ok(
    p1.meet_id === 1 && p1.seq === 1 && p1.athlete_id === 1 && p1.height_id === 1 &&
      p1.result === "clear",
    "S1 首笔携带场次/笔号/选手/杆高"
  );
  ok($("cur-name").textContent === "乙", "S1 点击后立即显示预计下一跳（乙）");
  ok($("call-badge").textContent.includes("预计"), "S1 徽标切换为预计");
  ok($("queue-info").textContent.includes("在途"), "S1 显示在途说明");
  ok($("ledger-wrap").textContent.includes("待回执"), "S1 流水出现待回执行");

  click("fail"); // 回执未到，预填第二笔：乙 h120 失败
  await tick();
  ok(scoreCalls().length === 1, "S1 预填不抢发（仍只有首笔在途）");
  ok($("queue-info").textContent.includes("已预填"), "S1 显示已预填");
  ok($("ledger-wrap").textContent.includes("已预填"), "S1 流水出现预填行");

  // 首笔回执：确认入账，权威叫号与页面预计一致（乙@120）
  respondJson(scoreCalls()[0], {
    ok: true,
    recorded: { seq: 1, result: "clear" },
    state: makeState([{ seq: 1, athlete_id: 1, height_id: 1, result: "clear" }]),
  });
  await tick();
  ok(scoreCalls().length === 2, "S1 首笔确认后自动续交预填笔");
  const p2 = payloadOf(scoreCalls()[1]);
  ok(
    p2.seq === 2 && p2.athlete_id === 2 && p2.height_id === 1 && p2.result === "fail",
    "S1 续交的正是预填笔（乙@120 失败）"
  );
  ok($("cur-name").textContent === "乙", "S1 续交后显示下一预计（乙失败后仍待跳，仍叫乙）");

  // 第二笔回执入账
  respondJson(scoreCalls()[1], {
    ok: true,
    recorded: { seq: 2, result: "fail" },
    state: makeState([
      { seq: 1, athlete_id: 1, height_id: 1, result: "clear" },
      { seq: 2, athlete_id: 2, height_id: 1, result: "fail" },
    ]),
  });
  await tick();
  ok($("call-badge").textContent === "已确认", "S1 两笔入账后回到已确认");
  ok(($("ledger-wrap").textContent.match(/已入账/g) || []).length === 2,
     "S1 流水两笔均已入账");
  ok($("queue-info").textContent.includes("点击结果即提交"), "S1 队列清空恢复空闲");
}

/* ---------- 场景 2：首笔被拒，丢弃预填并说明原因 ---------- */

async function scenarioReject() {
  boot(makeState([]));
  await tick(30);
  click("pass");
  await tick();
  click("clear"); // 预填
  await tick();
  ok($("queue-info").textContent.includes("已预填"), "S2 预填已就位");

  respondJson(scoreCalls()[0], {
    ok: false,
    reason: "叫号已过期：本页对应第 1 笔，当前应为第 2 笔，请刷新页面后再记分",
    state: makeState([{ seq: 1, athlete_id: 1, height_id: 1, result: "fail" }]),
  });
  await tick();
  ok(scoreCalls().length === 1, "S2 首笔被拒后预填未发出");
  ok($("call-error").textContent.includes("叫号已过期"), "S2 展示服务端拒因");
  ok($("call-error").textContent.includes("预填"), "S2 说明预填已被丢弃");
  ok(!$("queue-info").textContent.includes("已预填"), "S2 预填说明已清除");
  ok($("cur-name").textContent === "甲", "S2 按权威赛况恢复（甲失败后仍待跳）");
  ok(!buttonsDisabled(), "S2 按钮恢复可用");
}

/* ---------- 场景 3：回执超时 → 暂停 → 流水核对已入账 → 自动续交 ---------- */

async function scenarioTimeoutLanded() {
  boot(makeState([]), 60);
  await tick(30);
  click("fail");
  await tick();
  click("clear"); // 预填第二笔
  await tick();
  // 不响应首笔，等超时（60ms）触发暂停
  await tick(120);
  ok($("call-warn").style.display === "block", "S3 超时后显示暂停提示");
  ok($("call-warn").textContent.includes("试跳流水"), "S3 提示到流水核对");
  ok(buttonsDisabled(), "S3 暂停期间按钮禁用");
  ok(scoreCalls().length === 1, "S3 暂停期间预填未发出");

  // 裁判点“重新同步”：流水显示该笔其实已入账
  $("resync-btn").click();
  await tick();
  ok(stateCalls().length === 1, "S3 重新同步拉取权威赛况");
  respondJson(stateCalls()[0], makeState([
    { seq: 1, athlete_id: 1, height_id: 1, result: "fail" },
  ]));
  await tick();
  ok($("call-warn").style.display === "none", "S3 核对入账后解除暂停");
  ok(scoreCalls().length === 2, "S3 核对入账后自动续交预填笔");
  const p2 = payloadOf(scoreCalls()[1]);
  ok(p2.seq === 2 && p2.athlete_id === 1 && p2.result === "clear",
     "S3 续交的预填笔内容正确");
  // 收尾：响应续交笔并排空定时器，避免泄漏到下一个场景
  respondJson(scoreCalls()[1], {
    ok: true,
    recorded: { seq: 2, result: "clear" },
    state: makeState([
      { seq: 1, athlete_id: 1, height_id: 1, result: "fail" },
      { seq: 2, athlete_id: 1, height_id: 1, result: "clear" },
    ]),
  });
  await tick(200);
}

/* ---------- 场景 4：回执超时 → 流水核对未入账 → 丢弃并恢复 ---------- */

async function scenarioTimeoutLost() {
  boot(makeState([]), 60);
  await tick(30);
  click("fail");
  await tick();
  click("pass"); // 预填
  await tick(120);
  ok($("call-warn").style.display === "block", "S4 超时后暂停");

  $("resync-btn").click();
  await tick();
  respondJson(stateCalls()[0], makeState([])); // 流水中没有该笔
  await tick();
  ok(scoreCalls().length === 1, "S4 未入账则不续交");
  ok($("call-error").textContent.includes("未入账"), "S4 说明该笔未入账");
  ok($("call-error").textContent.includes("预填已丢弃"), "S4 说明预填被丢弃");
  ok($("call-warn").style.display === "none", "S4 解除暂停");
  ok(!buttonsDisabled(), "S4 按钮恢复，可按当前叫号重录");
  ok($("seq-num").textContent === "1", "S4 恢复到第 1 笔");
  await tick(200); // 排空本场景定时器，避免泄漏到下一个场景
}

/* ---------- 场景 5：清空重开后旧场在途笔被退回（页面侧表现） ---------- */

async function scenarioOldMeetRejected() {
  boot(makeState([], { meet_id: 3 }));
  await tick(30);
  click("clear");
  await tick();
  // 期间另一页面清空重开：首笔回执为场次不符
  respondJson(scoreCalls()[0], {
    ok: false,
    reason: "场次已对不上：该笔属于第 3 场，清空重开后当前为第 4 场……",
    state: makeState([], { meet_id: 4 }),
  });
  await tick();
  ok($("call-error").textContent.includes("场次已对不上"), "S5 展示场次不符原因");
  ok($("meet-num").textContent === "4", "S5 页面切换到第 4 场");
  ok($("seq-num").textContent === "1", "S5 笔号回到新场第 1 笔");
}

(async () => {
  await scenarioFastFollow();
  await scenarioReject();
  await scenarioTimeoutLanded();
  await scenarioTimeoutLost();
  await scenarioOldMeetRejected();
  if (failures) {
    console.error(`\n${failures} 项失败`);
    process.exit(1);
  }
  console.log("\n页面状态机 5 个场景全部通过");
})();
