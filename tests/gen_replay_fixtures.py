"""生成 tests/fixtures/replay_cases.json：用 Python 引擎算出各前缀的权威叫号，

供 tests/test_board_js.js 核对页面端 JS 重放（预测下一跳）与引擎完全一致。

用法：python tests/gen_replay_fixtures.py
"""

import json
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.engine import RESULTS, replay  # noqa: E402

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                   "fixtures", "replay_cases.json")


def play_case(rng, n_athletes, n_heights, max_plays):
    """构造一场合法比赛：每步从当前叫号出发随机选一个结果，直到结束或打满。"""
    athletes = [
        {"id": i + 1, "name": "选手%d" % (i + 1), "ord": i}
        for i in range(n_athletes)
    ]
    heights = [
        {"id": (i + 1) * 10, "value": 120.0 + i * 5, "ord": i}
        for i in range(n_heights)
    ]
    attempts = []
    prefixes = []  # 每个前缀（含空前缀）重放后的权威状态
    for _ in range(max_plays):
        rep = replay(athletes, heights, attempts)
        prefixes.append(_expect(rep))
        if rep["finished"]:
            break
        cur = rep["current"]
        attempts.append(
            {
                "seq": rep["seq"],
                "athlete_id": cur.athlete_id,
                "height_id": cur.height_id,
                "result": rng.choice(RESULTS),
            }
        )
    rep = replay(athletes, heights, attempts)
    prefixes.append(_expect(rep))
    return {
        "athletes": athletes,
        "heights": heights,
        "attempts": attempts,
        "prefixes": prefixes,
    }


def _expect(rep):
    cur = rep["current"]
    return {
        "seq": rep["seq"],
        "finished": rep["finished"],
        "current": None
        if cur is None
        else {"athlete_id": cur.athlete_id, "height_id": cur.height_id},
        "strike": {str(k): v for k, v in rep["strike"].items()},
        "alive": sorted(rep["alive"]),
    }


def main():
    rng = random.Random(20261203)
    cases = []
    # 固定边界用例 + 随机长局
    for n_a, n_h, plays in [(1, 1, 12), (2, 2, 30), (3, 3, 60), (4, 2, 60), (2, 4, 60)]:
        cases.append(play_case(rng, n_a, n_h, plays))
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(cases, f, ensure_ascii=False, indent=1)
    total = sum(len(c["prefixes"]) for c in cases)
    print("已生成 %d 个场次、%d 个前缀快照 -> %s" % (len(cases), total, OUT))


if __name__ == "__main__":
    main()
