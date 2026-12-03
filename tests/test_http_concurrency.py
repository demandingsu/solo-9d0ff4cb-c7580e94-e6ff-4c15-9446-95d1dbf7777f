"""真实 HTTP 并发测试：对运行中的 gunicorn（2 worker）同时记分/改判，
并演示慢网（SCORE_DELAY_MS 延迟回执）下的连续两笔记分与重开退回。

用法：先启动服务，再执行本脚本并传入 base URL。
  BASE_URL=http://127.0.0.1:8000 python tests/test_http_concurrency.py
"""

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.engine import replay  # noqa: E402  与页面 JS 同一套规则，用于本地预演

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")


def http(path, data=None):
    url = BASE + path
    if data is None:
        with urllib.request.urlopen(url, timeout=30) as r:
            return r.status, r.read().decode()
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(url, data=body, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def get_state():
    _, body = http("/api/state")
    return json.loads(body)


def post_form(path, data):
    # 不自动跟随重定向；302 即事务已受理
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(BASE + path, data=body, method="POST")
    opener = urllib.request.OpenerDirector()
    opener.add_handler(urllib.request.HTTPHandler())
    try:
        with opener.open(req, timeout=30) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def post_json(path, payload):
    body = json.dumps(payload).encode()
    req = urllib.request.Request(
        BASE + path, data=body, method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def score_current(result):
    st = get_state()
    return post_json("/api/score", {
        "meet_id": st["meet_id"], "seq": st["seq"],
        "athlete_id": st["current"]["athlete_id"],
        "height_id": st["current"]["height_id"], "result": result,
    })


def main():
    # 1. 重置并录入
    post_form("/reset", {})
    post_form("/setup", {"names": "甲\n乙\n丙", "heights": "120 125 130"})
    s = get_state()
    assert s["ready"] and s["seq"] == 1 and s["current"]["athlete"] == "甲", s
    meet = s["meet_id"]
    # 记下本场首叫：稍后模拟“页面停在旧场、回执极慢”的在途笔
    first_meet = meet
    first_call = {
        "meet_id": meet,
        "seq": s["seq"],
        "athlete_id": s["current"]["athlete_id"],
        "height_id": s["current"]["height_id"],
    }
    print(f"[OK] 开赛：第 {meet} 场，首叫 {s['current']['athlete']} @ {s['current']['height']}")

    # 2. 8 个线程同时对同一叫号记“失败”
    payload = {
        "meet_id": meet,
        "seq": s["seq"],
        "athlete_id": s["current"]["athlete_id"],
        "height_id": s["current"]["height_id"],
        "result": "fail",
    }
    codes = []
    barrier = threading.Barrier(8)

    def worker():
        barrier.wait()
        codes.append(post_form("/score", payload))

    ts = [threading.Thread(target=worker) for _ in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()

    s2 = get_state()
    print("并发记分返回码:", sorted(codes), "（被拒请求同样 302 回主页闪提示）")
    assert all(code == 302 for code in codes)
    assert s2["seq"] == 2, f"8 个并发应只入 1 笔，实际 seq={s2['seq']}"
    print(f"[OK] 8 并发同一叫号：仅 1 笔入账，当前 seq={s2['seq']}，叫号={s2['current']}")

    # 3. 过期 seq 记分应被拒（模拟另一页面未刷新）
    post_form("/score", payload)
    s3 = get_state()
    assert s3["seq"] == 2, "过期叫号不得入账"
    print(f"[OK] 过期页面记分被拒，seq 仍为 {s3['seq']}")

    # 4. 慢网连续记分：首笔回执未到时本地预演下一叫号并预填，回执确认后续交
    st = get_state()
    pre = replay(
        st["athletes"], st["heights"],
        st["attempts"] + [{
            "seq": st["seq"],
            "athlete_id": st["current"]["athlete_id"],
            "height_id": st["current"]["height_id"],
            "result": "fail",
        }],
    )
    assert pre["current"] is not None, "本局应仍有人待跳，可预填"
    prefill = {
        "meet_id": st["meet_id"],
        "seq": pre["seq"],
        "athlete_id": pre["current"].athlete_id,
        "height_id": pre["current"].height_id,
        "result": "pass",
    }
    t0 = time.time()
    r1 = post_json("/api/score", {
        "meet_id": st["meet_id"], "seq": st["seq"],
        "athlete_id": st["current"]["athlete_id"],
        "height_id": st["current"]["height_id"], "result": "fail",
    })
    dt = time.time() - t0
    assert r1["ok"], r1
    # 回执里的权威叫号必须与本地预演一致（页面据此校验预填是否还有效）
    got = r1["state"]["current"]
    assert r1["state"]["seq"] == prefill["seq"]
    assert (got["athlete_id"], got["height_id"]) == (
        prefill["athlete_id"], prefill["height_id"])
    # 首笔确认入账后才续交预填笔
    r2 = post_json("/api/score", prefill)
    assert r2["ok"] and r2["recorded"]["seq"] == prefill["seq"], r2
    print(f"[OK] 连续两笔入账：首笔回执耗时 {dt:.2f}s（SCORE_DELAY_MS 演示延迟），"
          f"预填第 {prefill['seq']} 笔续交成功，当前 seq={r2['state']['seq']}")

    # 5. 清空重开后，旧场在途记分即使编号相同也退回
    # 模拟：页面在本场首叫时提交的一笔，回执慢到重开之后才到达
    post_form("/reset", {})
    post_form("/setup", {"names": "甲\n乙\n丙", "heights": "120 125 130"})
    sn = get_state()
    assert sn["meet_id"] != first_meet, "重开必须换场次"
    assert (sn["seq"], sn["current"]["athlete_id"], sn["current"]["height_id"]) == (
        first_call["seq"], first_call["athlete_id"], first_call["height_id"]), \
        "本用例要求重开后笔号/选手/高度编号与旧场首叫完全重合"
    r_old = post_json("/api/score", {**first_call, "result": "clear"})
    assert r_old["ok"] is False and "场次" in r_old["reason"], r_old
    assert r_old["state"]["seq"] == 1 and r_old["state"]["attempts"] == []
    r_new = post_json("/api/score", {
        "meet_id": sn["meet_id"], "seq": 1,
        "athlete_id": sn["current"]["athlete_id"],
        "height_id": sn["current"]["height_id"], "result": "clear",
    })
    assert r_new["ok"], r_new
    print(f"[OK] 重开退回：旧场（第 {first_meet} 场）在途笔被拒（{r_old['reason'][:24]}…），"
          f"第 {sn['meet_id']} 场同编号叫号正常入账")

    # 6. 跨高度淘汰链路：按当前叫号依次记分
    plan = ["fail", "fail", "pass", "clear", "clear", "fail", "fail", "fail"]
    for result in plan:
        st = get_state()
        if st["finished"]:
            break
        r = score_current(result)
        assert r["ok"], r
    final = get_state()
    print(f"[OK] 完整赛程后：alive={final['alive']} finished={final['finished']} "
          f"strike={final['strike']}")

    # 7. 改判冲突（针对当前库里第一条免跳/过杆记录尝试制造冲突）
    # 先制造已知结构：重置后重走 甲失败、甲免跳、乙过杆
    post_form("/reset", {})
    post_form("/setup", {"names": "甲\n乙", "heights": "120 125"})
    for result in ["fail", "pass", "clear"]:
        r = score_current(result)
        assert r["ok"], r
    before = get_state()
    before_rows = _attempt_rows()
    # 第 2 笔（甲免跳）改失败 -> 第 3 笔应冲突，事务回滚、赛况照旧
    import http.cookiejar
    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(cj),
        urllib.request.HTTPRedirectHandler(),
    )
    body = urllib.parse.urlencode(
        {"meet_id": before["meet_id"], "seq": 2, "result": "fail"}).encode()
    req = urllib.request.Request(BASE + "/correct", data=body, method="POST")
    with opener.open(req) as r:
        text = r.read().decode()
    print("改判被拒后页面提示片段:",
          [line.strip() for line in text.splitlines() if "冲突" in line][:1])
    after = get_state()
    after_rows = _attempt_rows()
    assert after["seq"] == before["seq"], "冲突后笔数不得变化"
    assert after_rows == before_rows, "冲突后试跳记录必须照旧"
    assert dict(after_rows[1])["result"] == "pass", "第 2 笔必须仍是免跳"
    print(f"[OK] 改判冲突被拒并回滚，赛况照旧 seq={after['seq']}，第2笔仍为免跳")

    print("\n全部 HTTP 并发/冲突/连续记分断言通过")


def _attempt_rows():
    import sqlite3
    db = os.environ.get("DATABASE", "/tmp/meet_http.db")
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute(
        "SELECT seq,athlete_id,height_id,result FROM attempt ORDER BY seq")]
    conn.close()
    return rows


if __name__ == "__main__":
    main()
