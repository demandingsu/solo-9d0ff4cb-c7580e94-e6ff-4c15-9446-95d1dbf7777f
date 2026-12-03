"""校运会跳高叫号台 Flask 应用。

页面：
  GET  /            叫号台主页（显示当前姓名/高度、记分按钮、改判区、赛况）
  GET  /setup       录入选手名单与横杆高度
  POST /setup       保存（已有试跳记录时禁止）
  POST /score       裁判记分（表单，无 JS 兜底）：过杆/失败/免跳
  POST /api/score   裁判记分（JSON 回执）：场次+笔号+选手+杆高全吻合才入账
  POST /correct     改判旧记录（冲突则指出第一条冲突，赛况照旧）
  POST /reset       清空全部数据（场次号 +1，旧场在途记分一律退回）
  GET  /api/state   当前赛况 JSON（供页面轮询与本地重放）

慢网连续记分：
  叫号页点击结果后立即按本页赛况本地重放，显示预计下一跳；首笔回执未到前
  可预填一笔，回执确认入账后才续交；回执超时则暂停续交并提示到流水核对。
  服务端按写入时的叫号核对场次/笔号/选手/杆高，全部吻合才记分。
  环境变量 SCORE_DELAY_MS 可人为延迟 /api/score 回执，用于演示慢网预填。
"""

from __future__ import annotations

import os
import sqlite3
import time

from flask import (
    Flask,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

from . import db as dbmod
from .engine import RESULT_LABELS, RESULTS, EngineError, replay


def create_app(database=None):
    app = Flask(__name__)
    app.config["DATABASE"] = database or os.environ.get(
        "DATABASE", os.path.join(app.instance_path, "meet.db")
    )
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-secret-change-me")
    # 人为延迟记分回执的毫秒数（演示慢网下的预填/续交），默认 0
    app.config["SCORE_DELAY_MS"] = int(os.environ.get("SCORE_DELAY_MS", "0"))
    # 页面等待首笔回执的超时（毫秒），超时即暂停续交并提示核对流水
    app.config["RECEIPT_TIMEOUT_MS"] = int(
        os.environ.get("RECEIPT_TIMEOUT_MS", "10000")
    )
    os.makedirs(os.path.dirname(app.config["DATABASE"]), exist_ok=True)

    app.teardown_appcontext(dbmod.close_db)
    with app.app_context():
        dbmod.init_db(app)

    # ---------- 状态组装 ----------

    def build_state():
        db = dbmod.get_db()
        athletes = dbmod.load_athletes(db)
        heights = dbmod.load_heights(db)
        attempts = dbmod.load_attempts(db)
        rep = replay(athletes, heights, attempts)

        a_map = {a["id"]: a for a in athletes}
        h_map = {h["id"]: h for h in heights}
        current = rep["current"]

        # 每位选手各高度的记录（用于赛况表）
        grid = {}
        for att in attempts:
            grid.setdefault(att["athlete_id"], {})[att["height_id"]] = att

        return {
            "athletes": athletes,
            "heights": heights,
            "attempts": attempts,
            "a_map": a_map,
            "h_map": h_map,
            "replay": rep,
            "grid": grid,
            "current": current,
            "ready": bool(athletes and heights),
            "meet_id": dbmod.get_meet_id(db),
        }

    def state_json(st):
        """供 /api/state、/api/score 回执与主页内嵌使用的完整赛况。

        含名单/高度/流水，页面据此在本地重放规则、预测下一跳。
        """
        rep = st["replay"]
        cur = rep["current"]
        return {
            "ready": st["ready"],
            "finished": rep["finished"],
            "meet_id": st["meet_id"],
            "seq": rep["seq"],
            "current": None
            if cur is None
            else {
                "athlete_id": cur.athlete_id,
                "height_id": cur.height_id,
                "athlete": st["a_map"][cur.athlete_id]["name"],
                "height": st["h_map"][cur.height_id]["value"],
            },
            "strike": st["replay"]["strike"],
            "alive": sorted(rep["alive"]),
            "athletes": [
                {"id": a["id"], "name": a["name"], "ord": a["ord"]}
                for a in st["athletes"]
            ],
            "heights": [
                {"id": h["id"], "value": h["value"], "ord": h["ord"]}
                for h in st["heights"]
            ],
            "attempts": [
                {
                    "seq": a["seq"],
                    "athlete_id": a["athlete_id"],
                    "height_id": a["height_id"],
                    "result": a["result"],
                }
                for a in st["attempts"]
            ],
        }

    # ---------- 页面 ----------

    @app.route("/")
    def index():
        st = build_state()
        return render_template(
            "index.html",
            st=st,
            labels=RESULT_LABELS,
            st_json=state_json(st),
            receipt_timeout_ms=app.config["RECEIPT_TIMEOUT_MS"],
        )

    @app.route("/setup", methods=["GET", "POST"])
    def setup():
        db = dbmod.get_db()
        if request.method == "POST":
            names = _parse_names(request.form.get("names", ""))
            values, herr = _parse_heights(request.form.get("heights", ""))
            if not names:
                flash("名单不能为空（每行一个姓名）", "error")
            elif herr:
                flash(herr, "error")
            else:
                dbmod.begin_immediate()
                try:
                    if dbmod.load_attempts(db):
                        db.execute("ROLLBACK")
                        flash("已有试跳记录，请先清空再重新录入", "error")
                    else:
                        dbmod.replace_roster(db, names, values)
                        db.execute("COMMIT")
                        flash(
                            "已录入 %d 名选手、%d 个高度"
                            % (len(names), len(values)),
                            "ok",
                        )
                        return redirect(url_for("index"))
                except Exception:
                    _safe_rollback(db)
                    raise
        return render_template(
            "setup.html",
            athletes=dbmod.load_athletes(db),
            heights=dbmod.load_heights(db),
        )

    @app.route("/score", methods=["POST"])
    def score():
        meet_id = _to_int(request.form.get("meet_id"))
        seq = _to_int(request.form.get("seq"))
        aid = _to_int(request.form.get("athlete_id"))
        hid = _to_int(request.form.get("height_id"))
        result = request.form.get("result", "")
        ok, reason = _record_score(meet_id, seq, aid, hid, result)
        if ok:
            flash(
                "已记录：%s —— %s" % (_call_desc(aid, hid), RESULT_LABELS[result]),
                "ok",
            )
        else:
            flash(reason, "error")
        return redirect(url_for("index"))

    @app.route("/api/score", methods=["POST"])
    def api_score():
        """记分并返回 JSON 回执：确认入账或说明拒因，并附最新赛况。

        慢网演示：SCORE_DELAY_MS>0 时先睡眠再处理，模拟回执延迟。
        """
        delay_ms = app.config["SCORE_DELAY_MS"]
        if delay_ms > 0:
            time.sleep(delay_ms / 1000.0)  # 在拿写锁之前睡眠，模拟网络而非占锁

        payload = request.get_json(silent=True) or request.form
        meet_id = _to_int(payload.get("meet_id"))
        seq = _to_int(payload.get("seq"))
        aid = _to_int(payload.get("athlete_id"))
        hid = _to_int(payload.get("height_id"))
        result = payload.get("result", "")

        ok, reason = _record_score(meet_id, seq, aid, hid, result)
        body = {"ok": ok, "state": state_json(build_state())}
        if ok:
            body["recorded"] = {
                "seq": seq,
                "athlete_id": aid,
                "height_id": hid,
                "result": result,
                "result_label": RESULT_LABELS[result],
            }
        else:
            body["reason"] = reason
        return jsonify(body)

    def _record_score(meet_id, seq, aid, hid, result):
        """在写事务内核对场次+叫号并入账，返回 (是否入账, 拒因/None)。

        核对全部以事务生效瞬间的赛况为准：场次号、笔号、选手、杆高
        有一项不吻合即回滚，保证每次叫号只收一笔、旧场在途笔一律退回。
        """
        if result not in RESULTS:
            return False, "无效的试跳结果"
        db = dbmod.begin_immediate()
        try:
            cur_meet = dbmod.get_meet_id(db)
            if meet_id != cur_meet:
                db.execute("ROLLBACK")
                if meet_id is None:
                    return False, "缺少场次编号，请刷新页面后再记分"
                return False, (
                    "场次已对不上：该笔属于第 %d 场，清空重开后当前为第 %d 场，"
                    "这笔记分（含可能的本页预填）已丢弃，请按当前叫号重新录入"
                    % (meet_id, cur_meet)
                )
            state = _snapshot(db)
            rep = replay(state["athletes"], state["heights"], state["attempts"])
            conflict = _check_call(rep, seq, aid, hid)
            if conflict:
                db.execute("ROLLBACK")
                return False, conflict
            db.execute(
                "INSERT INTO attempt(athlete_id, height_id, result) VALUES (?, ?, ?)",
                (aid, hid, result),
            )
            db.execute("COMMIT")
            return True, None
        except Exception:
            _safe_rollback(db)
            raise

    @app.route("/correct", methods=["POST"])
    def correct():
        meet_id = _to_int(request.form.get("meet_id"))
        seq = _to_int(request.form.get("seq"))
        new_result = request.form.get("result", "")
        if new_result not in RESULTS:
            flash("改判结果无效", "error")
            return redirect(url_for("index"))

        db = dbmod.begin_immediate()
        try:
            cur_meet = dbmod.get_meet_id(db)
            if meet_id != cur_meet:
                db.execute("ROLLBACK")
                flash(
                    "场次已对不上：该改判来自第 %s 场，清空重开后当前为第 %d 场，"
                    "已丢弃；请刷新页面" % (meet_id if meet_id is not None else "未知", cur_meet),
                    "error",
                )
                return redirect(url_for("index"))
            state = _snapshot(db)
            target = next(
                (a for a in state["attempts"] if a["seq"] == seq), None
            )
            if target is None:
                db.execute("ROLLBACK")
                flash("找不到第 %d 笔记录" % seq, "error")
                return redirect(url_for("index"))
            if target["result"] == new_result:
                db.execute("ROLLBACK")
                flash("新结果与原记录相同，无需改判", "error")
                return redirect(url_for("index"))

            # 从被改判那笔起重放，找第一条与现存记录不符的叫号
            prefix = [a for a in state["attempts"] if a["seq"] < seq]
            later = [a for a in state["attempts"] if a["seq"] > seq]
            trial = prefix + [
                {
                    "seq": seq,
                    "athlete_id": target["athlete_id"],
                    "height_id": target["height_id"],
                    "result": new_result,
                }
            ]
            conflict = _first_conflict(
                state["athletes"], state["heights"], trial, later
            )
            if conflict:
                db.execute("ROLLBACK")
                flash("改判被拒：" + conflict, "error")
                return redirect(url_for("index"))

            db.execute(
                "UPDATE attempt SET result = ? WHERE seq = ?", (new_result, seq)
            )
            db.execute("COMMIT")
        except Exception:
            _safe_rollback(db)
            raise
        flash(
            "第 %d 笔已改判为“%s”，后续叫号仍然一致"
            % (seq, RESULT_LABELS[new_result]),
            "ok",
        )
        return redirect(url_for("index"))

    @app.route("/reset", methods=["POST"])
    def reset():
        db = dbmod.begin_immediate()
        try:
            dbmod.wipe_all(db)
            db.execute("COMMIT")
        except Exception:
            _safe_rollback(db)
            raise
        flash("已清空全部名单、高度与试跳记录", "ok")
        return redirect(url_for("setup"))

    @app.route("/api/state")
    def api_state():
        return jsonify(state_json(build_state()))

    # ---------- 辅助 ----------

    def _snapshot(db):
        return {
            "athletes": dbmod.load_athletes(db),
            "heights": dbmod.load_heights(db),
            "attempts": dbmod.load_attempts(db),
        }

    def _safe_rollback(db):
        try:
            db.execute("ROLLBACK")
        except sqlite3.Error:
            pass  # 事务已结束（含已回滚），无需再抛，避免掩盖原始异常

    def _check_call(rep, seq, aid, hid):
        """核对一笔记分是否正好对应本次叫号，不符返回冲突说明。"""
        if rep["finished"]:
            return "比赛已结束（无人待跳），不再接受记分"
        cur = rep["current"]
        if seq != rep["seq"]:
            return (
                "叫号已过期：本页对应第 %d 笔，当前应为第 %d 笔，"
                "请刷新页面后再记分" % (seq, rep["seq"])
            )
        if aid != cur.athlete_id or hid != cur.height_id:
            return (
                "叫号已变更：当前应叫 %s，请刷新页面后再记分"
                % _call_desc(cur.athlete_id, cur.height_id)
            )
        return None

    def _first_conflict(athletes, heights, trial, later):
        """把 trial 当作前缀重放，逐条核对 later，返回第一条冲突说明。"""
        try:
            rep = replay(athletes, heights, trial)
        except EngineError as e:
            return "重放至第 %d 笔即不成立：%s" % (len(trial), e)
        for old in later:
            cur = rep["current"]
            if cur is None:
                return (
                    "第 %d 笔冲突：改判后比赛已结束，但原记录仍有 %s 的试跳"
                    % (
                        old["seq"],
                        _name_of(athletes, old["athlete_id"]),
                    )
                )
            if (
                old["athlete_id"] != cur.athlete_id
                or old["height_id"] != cur.height_id
            ):
                return (
                    "第 %d 笔冲突：改判后应叫「%s / %s」，"
                    "而原记录是「%s / %s」；赛况照旧"
                    % (
                        old["seq"],
                        _name_of(athletes, cur.athlete_id),
                        _height_of(heights, cur.height_id),
                        _name_of(athletes, old["athlete_id"]),
                        _height_of(heights, old["height_id"]),
                    )
                )
            trial = trial + [
                {
                    "seq": old["seq"],
                    "athlete_id": old["athlete_id"],
                    "height_id": old["height_id"],
                    "result": old["result"],
                }
            ]
            rep = replay(athletes, heights, trial)
        return None

    def _call_desc(aid, hid):
        st = build_state()
        try:
            name = st["a_map"][aid]["name"]
            value = st["h_map"][hid]["value"]
        except KeyError:
            return "第 %s 人 / 高度#%s" % (aid, hid)
        return "%s / 高度 %s" % (name, value)

    def _parse_names(raw):
        names = []
        seen = set()
        for line in raw.splitlines():
            n = line.strip()
            if n and n not in seen:
                names.append(n)
                seen.add(n)
        return names

    def _parse_heights(raw):
        values = []
        for i, token in enumerate(raw.replace("，", ",").replace(",", " ").split()):
            try:
                v = float(token)
            except ValueError:
                return None, "高度第 %d 项不是数字：%s" % (i + 1, token)
            if v <= 0:
                return None, "高度必须为正数：%s" % token
            values.append(v)
        if values != sorted(values) or len(set(values)) != len(values):
            return None, "横杆高度必须严格递增且不重复"
        return values, None

    def _to_int(v):
        try:
            return int(v)
        except (TypeError, ValueError):
            return None

    def _name_of(athletes, aid):
        for a in athletes:
            if a["id"] == aid:
                return a["name"]
        return "#%s" % aid

    def _height_of(heights, hid):
        for h in heights:
            if h["id"] == hid:
                return str(h["value"])
        return "#%s" % hid

    return app
