"""Flask 集成测试：网页流程、跨高度淘汰、改判冲突、并发只收一笔、
慢网连续记分（场次核对、两笔连续入账、重开退回旧场在途笔）。

直接用 WSGI test client（单进程）+ 线程池打并发，
另由 test_http_concurrency.py 用真实 gunicorn 双 worker 复测。
"""

import os
import sys
import tempfile
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app  # noqa: E402


def make_app():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    app = create_app(database=path)
    app.config["TESTING"] = True
    return app, path


def setup_meet(client, names=("甲", "乙"), heights="120 125"):
    r = client.post(
        "/setup",
        data={"names": "\n".join(names), "heights": heights},
        follow_redirects=True,
    )
    assert r.status_code == 200
    return r


def state_json(client):
    r = client.get("/api/state")
    assert r.status_code == 200
    return r.get_json()


def score(client, seq, aid, hid, result, meet=None):
    """表单记分（无 JS 兜底路径）；未给场次时取当前场次。"""
    if meet is None:
        meet = state_json(client)["meet_id"]
    return client.post(
        "/score",
        data={
            "meet_id": meet,
            "seq": seq,
            "athlete_id": aid,
            "height_id": hid,
            "result": result,
        },
        follow_redirects=False,
    )


def api_score(client, meet, seq, aid, hid, result):
    """JSON 记分（叫号页连续记分路径），返回解析后的回执 dict。"""
    r = client.post(
        "/api/score",
        json={
            "meet_id": meet,
            "seq": seq,
            "athlete_id": aid,
            "height_id": hid,
            "result": result,
        },
    )
    assert r.status_code == 200
    return r.get_json()


def score_current(client, result):
    """按当前叫号走 JSON 记分并断言入账，返回回执。"""
    s = state_json(client)
    body = api_score(
        client, s["meet_id"], s["seq"],
        s["current"]["athlete_id"], s["current"]["height_id"], result,
    )
    assert body["ok"], body.get("reason")
    return body


def test_setup_and_first_call():
    app, path = make_app()
    with app.test_client() as c:
        setup_meet(c)
        s = state_json(c)
        assert s["ready"] and not s["finished"]
        assert s["seq"] == 1
        assert s["current"]["athlete"] == "甲"
        assert s["current"]["height"] == 120.0
        assert s["meet_id"] >= 1
        # 页面本地重放所需的完整数据都在
        assert len(s["athletes"]) == 2 and len(s["heights"]) == 2
        assert s["attempts"] == []
    os.unlink(path)


def test_setup_rejects_non_increasing_heights():
    app, path = make_app()
    with app.test_client() as c:
        r = c.post("/setup", data={"names": "甲", "heights": "130 120"},
                   follow_redirects=True)
        assert "严格递增" in r.get_data(as_text=True)
        assert state_json(c)["ready"] is False
    os.unlink(path)


def test_full_meet_cross_height_elimination():
    """跨高度三连败淘汰的完整 HTTP 链路，叫号全部以 /api/state 为准。"""
    app, path = make_app()
    with app.test_client() as c:
        setup_meet(c)
        plan = ["fail", "pass", "clear", "fail", "fail"]  # 引擎验证过的合法序列
        for result in plan:
            s = state_json(c)
            r = score(c, s["seq"], s["current"]["athlete_id"],
                      s["current"]["height_id"], result)
            assert r.status_code == 302
        s = state_json(c)
        # 甲：h120 失败1次(免跳保留) + h125 失败2次 = 3 连败，淘汰；剩乙
        assert s["alive"] == [2]
        assert s["current"]["athlete"] == "乙"
        assert s["current"]["height"] == 125.0
        # 乙再失败、免跳 -> 乙保留1败且无人在赛，比赛结束
        score_current(c, "fail")
        score_current(c, "pass")
        s = state_json(c)
        assert s["finished"] is True and s["current"] is None
    os.unlink(path)


def test_two_consecutive_scores_fast_follow():
    """慢网连续记分主流程（两笔连续入账）：

    第 1 笔提交后回执未到，页面按本页赛况+刚选结果预演下一叫号并预填；
    首笔确认后续交预填笔。服务端按写入时叫号核对，两笔都应入账。
    """
    app, path = make_app()
    with app.test_client() as c:
        setup_meet(c)
        s = state_json(c)
        meet = s["meet_id"]
        assert (s["seq"], s["current"]["athlete"]) == (1, "甲")

        # 首笔：甲 h120 失败 —— 提交后等待回执
        r1 = api_score(c, meet, 1, s["current"]["athlete_id"],
                       s["current"]["height_id"], "fail")
        assert r1["ok"] and r1["recorded"]["seq"] == 1
        # 回执带来权威赛况：失败后甲仍待跳，下一笔仍是 甲@120
        st1 = r1["state"]
        assert st1["seq"] == 2
        assert st1["current"]["athlete"] == "甲"
        assert st1["current"]["height"] == 120.0

        # 页面在首笔回执前预演出的“预计下一跳”应与回执一致（本地重放=服务端重放）
        # 预填第二笔：甲 h120 免跳，首笔确认后续交
        r2 = api_score(c, meet, st1["seq"], st1["current"]["athlete_id"],
                       st1["current"]["height_id"], "pass")
        assert r2["ok"] and r2["recorded"]["seq"] == 2
        st2 = r2["state"]
        assert st2["seq"] == 3
        assert st2["current"]["athlete"] == "乙"  # 甲免跳结束 h120，轮到乙

        rows = _raw_attempts(path)
        assert [(r["seq"], r["result"]) for r in rows] == [(1, "fail"), (2, "pass")]
    os.unlink(path)


def test_old_meet_inflight_rejected_after_reset():
    """清空重开后，即使笔号/选手/高度编号相同，旧场在途记分也退回。"""
    app, path = make_app()
    with app.test_client() as c:
        setup_meet(c)
        old = state_json(c)
        old_meet = old["meet_id"]
        old_call = (old["seq"], old["current"]["athlete_id"],
                    old["current"]["height_id"])

        # 裁判页面停在旧场，一笔在途；此时另一页面清空重开并原样录入
        c.post("/reset", follow_redirects=True)
        setup_meet(c)
        new = state_json(c)
        assert new["meet_id"] != old_meet, "重开必须换场次号"
        # 编号确实相同（AUTOINCREMENT 已重置）：笔号、选手 id、高度 id 全部重合
        new_call = (new["seq"], new["current"]["athlete_id"],
                    new["current"]["height_id"])
        assert new_call == old_call

        # 旧场在途笔到达：按场次退回，且说明原因；新场赛况不受影响
        r = api_score(c, old_meet, *old_call, "clear")
        assert r["ok"] is False
        assert "场次" in r["reason"] and "清空重开" in r["reason"]
        assert r["state"]["meet_id"] == new["meet_id"]
        assert r["state"]["seq"] == 1 and r["state"]["attempts"] == []

        # 同一页面换用新场次后，同一叫号可正常入账
        r2 = api_score(c, new["meet_id"], *new_call, "clear")
        assert r2["ok"] and r2["recorded"]["seq"] == 1
    os.unlink(path)


def test_api_score_rejects_mismatched_call():
    """预填对不上写入时叫号：选手不符即拒，赛况不变。"""
    app, path = make_app()
    with app.test_client() as c:
        setup_meet(c)
        s = state_json(c)
        wrong_aid = s["athletes"][1]["id"]  # 当前应叫甲，伪造成乙
        r = api_score(c, s["meet_id"], s["seq"], wrong_aid,
                      s["current"]["height_id"], "clear")
        assert r["ok"] is False
        assert "叫号已变更" in r["reason"]
        assert r["state"]["seq"] == 1 and r["state"]["attempts"] == []
    os.unlink(path)


def test_api_score_rejects_stale_seq():
    """首笔入账后，同笔号重复提交（如双击/重试）按过期叫号退回。"""
    app, path = make_app()
    with app.test_client() as c:
        setup_meet(c)
        s = state_json(c)
        payload = (s["meet_id"], s["seq"], s["current"]["athlete_id"],
                   s["current"]["height_id"])
        assert api_score(c, *payload, "fail")["ok"]
        r = api_score(c, *payload, "fail")
        assert r["ok"] is False and "叫号已过期" in r["reason"]
        assert r["state"]["seq"] == 2
        assert len(_raw_attempts(path)) == 1
    os.unlink(path)


def test_api_score_rejects_bad_result():
    app, path = make_app()
    with app.test_client() as c:
        setup_meet(c)
        s = state_json(c)
        r = api_score(c, s["meet_id"], s["seq"], s["current"]["athlete_id"],
                      s["current"]["height_id"], "bogus")
        assert r["ok"] is False and "无效" in r["reason"]
    os.unlink(path)


def test_stale_page_score_is_rejected():
    """两页场景：页面拿着旧 seq 记分，按生效时赛况核对应被拒，记录不增加。"""
    app, path = make_app()
    with app.test_client() as c:
        setup_meet(c)
        s1 = state_json(c)  # 页面A 停在 seq=1
        # 页面B 先记一笔
        score(c, s1["seq"], s1["current"]["athlete_id"], s1["current"]["height_id"], "fail")
        # 页面A 用过期 seq=1 再记
        r = score(c, 1, s1["current"]["athlete_id"], s1["current"]["height_id"], "fail")
        body = c.get("/").get_data(as_text=True)
        assert r.status_code == 302
        assert "叫号已过期" in body
        assert state_json(c)["seq"] == 2  # 只有一笔入账
    os.unlink(path)


def test_correction_conflict_is_flagged_and_data_untouched():
    """改判 s2 免跳->失败：重放 s3 应叫甲 h120，原 s3 是乙 h120，
    应指出第 3 笔冲突且赛况照旧。"""
    app, path = make_app()
    with app.test_client() as c:
        setup_meet(c)
        for result in ["fail", "pass", "clear"]:
            s = state_json(c)
            score(c, s["seq"], s["current"]["athlete_id"],
                  s["current"]["height_id"], result)
        before = state_json(c)
        # s2 = 甲 h120 免跳，改成失败
        r = c.post("/correct",
                   data={"meet_id": before["meet_id"], "seq": 2, "result": "fail"},
                   follow_redirects=True)
        body = r.get_data(as_text=True)
        assert "第 3 笔冲突" in body
        after = state_json(c)
        assert after["seq"] == before["seq"]  # 赛况照旧
        # 数据库里 s2 仍是免跳
        db_rows = _raw_attempts(path)
        assert dict(db_rows[1])["result"] == "pass"
    os.unlink(path)


def test_correction_accepted_when_no_conflict():
    """首笔改判（无后续记录）：甲 h120 失败 -> 过杆，应放行且叫号变为乙。"""
    app, path = make_app()
    with app.test_client() as c:
        setup_meet(c)
        score_current(c, "fail")
        meet = state_json(c)["meet_id"]
        r = c.post("/correct", data={"meet_id": meet, "seq": 1, "result": "clear"},
                   follow_redirects=True)
        assert "已改判" in r.get_data(as_text=True)
        s2 = state_json(c)
        assert s2["current"]["athlete"] == "乙"
        assert s2["strike"]["1"] == 0  # 过杆清零
    os.unlink(path)


def test_correction_rejects_foreign_meet():
    """改判也按场次核对：旧场页面的改判被退回，记录照旧。"""
    app, path = make_app()
    with app.test_client() as c:
        setup_meet(c)
        score_current(c, "fail")
        meet = state_json(c)["meet_id"]
        r = c.post("/correct",
                   data={"meet_id": meet + 99, "seq": 1, "result": "clear"},
                   follow_redirects=True)
        assert "场次已对不上" in r.get_data(as_text=True)
        assert dict(_raw_attempts(path)[0])["result"] == "fail"
    os.unlink(path)


def test_setup_locked_after_attempts():
    app, path = make_app()
    with app.test_client() as c:
        setup_meet(c)
        score_current(c, "fail")
        r = c.post("/setup", data={"names": "丙", "heights": "200"},
                   follow_redirects=True)
        assert "请先清空" in r.get_data(as_text=True)
        assert state_json(c)["current"]["athlete"] == "甲"
    os.unlink(path)


def test_reset_bumps_meet_and_wipes():
    """清空重开：数据清零、笔号从 1 重排、场次号递增。"""
    app, path = make_app()
    with app.test_client() as c:
        setup_meet(c)
        score_current(c, "fail")
        m1 = state_json(c)["meet_id"]
        c.post("/reset", follow_redirects=True)
        s = state_json(c)
        assert s["ready"] is False and s["attempts"] == []
        assert s["meet_id"] > m1
        setup_meet(c)
        s2 = state_json(c)
        assert s2["seq"] == 1 and s2["meet_id"] > m1
    os.unlink(path)


def test_concurrent_score_only_one_accepted():
    """同进程多线程同时打同一叫号：BEGIN IMMEDIATE 串行化，只收一笔。"""
    app, path = make_app()
    results = []
    with app.test_client() as setup_client:
        setup_meet(setup_client)
        snapshot = state_json(setup_client)  # 主线程先拿到第 1 笔叫号
    meet, seq, aid, hid = (
        snapshot["meet_id"],
        snapshot["seq"],
        snapshot["current"]["athlete_id"],
        snapshot["current"]["height_id"],
    )
    barrier = threading.Barrier(4)

    def worker():
        with app.test_client() as c:
            barrier.wait()
            r = score(c, seq, aid, hid, "fail", meet=meet)
            results.append(r.status_code)

    ts = [threading.Thread(target=worker) for _ in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    with app.test_client() as c:
        assert state_json(c)["seq"] == 2  # 4 个并发请求，仅 1 笔入账
    os.unlink(path)


def test_consecutive_scores_survive_interleaved_reject():
    """连续记分中夹一笔对不上的：对不上的退回，前后正常笔不受影响。"""
    app, path = make_app()
    with app.test_client() as c:
        setup_meet(c)
        s = state_json(c)
        meet = s["meet_id"]
        # 第 1 笔正常
        assert api_score(c, meet, 1, s["current"]["athlete_id"],
                         s["current"]["height_id"], "fail")["ok"]
        # 夹一笔：笔号对但选手对不上（如它页已推进后的过期预填）
        cur = state_json(c)["current"]
        other = next(a["id"] for a in state_json(c)["athletes"]
                     if a["id"] != cur["athlete_id"])
        r = api_score(c, meet, 2, other, cur["height_id"], "clear")
        assert r["ok"] is False
        # 正确预填笔续交仍入账
        r2 = api_score(c, meet, 2, cur["athlete_id"], cur["height_id"], "pass")
        assert r2["ok"] and r2["recorded"]["seq"] == 2
        assert [row["seq"] for row in _raw_attempts(path)] == [1, 2]
    os.unlink(path)


def _raw_attempts(path):
    import sqlite3
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute("SELECT * FROM attempt ORDER BY seq")]
    conn.close()
    return rows


def _run_all():
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print("PASS", fn.__name__)
    print(f"\n{len(fns)} 个集成测试全部通过")


if __name__ == "__main__":
    _run_all()
