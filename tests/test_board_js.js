/* 对拍测试：页面端 JS 重放（app/static/board.js）与 Python 引擎（app/engine.py）
 * 在同一份合法历史上逐前缀比对叫号/连续失败/在赛名单，保证“预计下一跳”
 * 与服务端写入时的核对结果一致。
 *
 * 用法：node tests/test_board_js.js
 * 固件由 tests/gen_replay_fixtures.py 生成（已随仓库提交）。
 */
"use strict";

const fs = require("fs");
const path = require("path");

const { hjReplay } = require("../app/static/board.js");

const cases = JSON.parse(
  fs.readFileSync(path.join(__dirname, "fixtures", "replay_cases.json"), "utf-8")
);

let checks = 0;
let failures = 0;

function eq(got, want, what) {
  const g = JSON.stringify(got);
  const w = JSON.stringify(want);
  checks += 1;
  if (g !== w) {
    failures += 1;
    console.error("FAIL", what, "\n  期望:", w, "\n  实际:", g);
  }
}

for (const [ci, c] of cases.entries()) {
  for (let n = 0; n < c.prefixes.length; n++) {
    const want = c.prefixes[n];
    const rep = hjReplay(c.athletes, c.heights, c.attempts.slice(0, n));
    const tag = `case#${ci} 前缀${n}`;
    eq(rep.seq, want.seq, tag + " seq");
    eq(rep.finished, want.finished, tag + " finished");
    eq(rep.current, want.current, tag + " current");
    const strike = {};
    for (const k of Object.keys(rep.strike)) strike[String(k)] = rep.strike[k];
    eq(strike, want.strike, tag + " strike");
    eq([...rep.alive].sort((a, b) => a - b), want.alive, tag + " alive");
  }
}

if (failures) {
  console.error(`\n${failures}/${checks} 项不一致`);
  process.exit(1);
}
console.log(`PASS JS 重放与 Python 引擎逐前缀一致（${cases.length} 个场次，${checks} 项断言）`);
