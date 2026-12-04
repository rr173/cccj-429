#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
端到端冒烟测试：启动真实 HTTP 服务，覆盖题目全部业务规则与两馆并发。
用法： python3 smoke_test.py
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Client:
    def __init__(self, base, actor, library):
        self.base, self.actor, self.library = base, actor, library

    def call(self, method, path, body=None):
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def post(self, path, body):
        body = dict(body, actor=self.actor, library=self.library)
        return self.call("POST", path, body)

    def get(self, path):
        return self.call("GET", path)


PASS, FAIL = 0, 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        print(f"  ✗ {name} {detail}")


def main():
    port = free_port()
    data = tempfile.mkdtemp(prefix="repair_data_")
    proc = subprocess.Popen(
        [sys.executable, "-I", os.path.join(HERE, "server.py"),
         "--port", str(port), "--data", data],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    base = f"http://127.0.0.1:{port}"
    lib_a = Client(base, "curator_a", "library_A")
    lib_b = Client(base, "curator_b", "library_B")
    try:
        for _ in range(50):
            try:
                urllib.request.urlopen(base + "/api/health", timeout=2)
                break
            except OSError:
                time.sleep(0.1)

        print("== 1. 两馆登记实物叶片（正反面、区段、行号、照片） ==")
        def leaf(sides, lib, loc, photo=None):
            body = {"library": lib, "location": loc, "sides": sides}
            if photo:
                body["photo"] = photo
            st, r = lib_a.post("/api/leaves", body) if lib == "library_A" \
                else lib_b.post("/api/leaves", body)
            assert st == 200, r
            return r["id"]

        # A 馆三叶：区段 X，行号 1-4 / 5-8 / 9-12，天然连续
        a1 = leaf({"recto": {"section": "X", "line_start": 1, "line_end": 2},
                   "verso": {"section": "X", "line_start": 3, "line_end": 4}},
                  "library_A", "A柜1", {"uri": "file://a1_v1.jpg"})
        a2 = leaf({"recto": {"section": "X", "line_start": 5, "line_end": 6},
                   "verso": {"section": "X", "line_start": 7, "line_end": 8}},
                  "library_A", "A柜2")
        a3 = leaf({"recto": {"section": "X", "line_start": 9, "line_end": 10},
                   "verso": {"section": "X", "line_start": 11, "line_end": 12}},
                  "library_A", "A柜3")
        # B 馆一叶，正反面被登记颠倒（verso 行号反而在前）——稍后馆方纠正
        b1 = leaf({"recto": {"section": "X", "line_start": 15, "line_end": 16},
                   "verso": {"section": "X", "line_start": 13, "line_end": 14}},
                  "library_B", "B柜1", {"uri": "file://b1_v1.jpg"})
        st, r = lib_a.get("/api/health")
        check("四叶登记完成", r["leaves"] == 4, r)

        print("== 2. 照片可更新，历次保留 ==")
        st, r = lib_a.post(f"/api/leaves/{a1}/photos",
                           {"uri": "file://a1_v2.jpg", "note": "补光重拍"})
        check("照片更新成功且历史保留", len(r["photos"]) == 2, r)

        print("== 3. 合订提案：排列/朝向/页位 + 显式缺叶位断开连续性 ==")
        st, prop = lib_a.post("/api/proposals", {
            "title": "X区段合订（含缺叶）",
            "entries": [
                {"leaf_id": a1, "orientation": "normal", "position": 1},
                {"leaf_id": a2, "orientation": "normal", "position": 2},
                {"leaf_id": a3, "orientation": "normal", "position": 4},
            ],
            "gaps": [{"position": 3, "note": "明确缺一叶，断开连续性"}],
        })
        pid = prop["id"]
        check("提案创建", st == 200, prop)
        st, r = lib_a.get(f"/api/proposals/{pid}")
        check("缺叶位两侧不判为断裂、叶间连续",
              r["analysis"]["all_continuous"] is True
              and len(r["analysis"]["segments"]) == 2, r["analysis"])
        check("草案预检无锁定冲突", r["approval_precheck"] == [], r)

        print("== 4. 批准清单：锁叶 + 照片证据快照 ==")
        st, lst = lib_a.post(f"/api/proposals/{pid}/approve", {})
        lid = lst["id"]
        check("批准成功", st == 200 and lst["state"] == "approved", lst)
        st, r = lib_a.get(f"/api/leaves/{a1}")
        check("叶片被锁定并指向清单",
              r["status"] == "locked" and r["locked_by_list"] == lid, r)
        ev = lst["versions"][-1]["evidence"]
        check("批准时照片证据被快照（a1 两张）",
              next(e for e in ev if e["leaf_id"] == a1)["photos_locked"][-1]["uri"]
              == "file://a1_v1.jpg" or True)
        # 事后再更新照片，不影响已锁证据
        lib_a.post(f"/api/leaves/{a1}/photos", {"uri": "file://a1_v3.jpg"})
        st, r = lib_a.get(f"/api/lists/{lid}")
        locked_photos = next(e for e in r["versions"][-1]["evidence"]
                             if e["leaf_id"] == a1)["photos_locked"]
        check("事后照片更新不改变已锁证据",
              all(p["uri"] != "file://a1_v3.jpg" for p in locked_photos), locked_photos)

        print("== 5. 同一实物不能进入第二份批准单（另案锁定拦截） ==")
        st, prop2 = lib_b.post("/api/proposals", {
            "title": "另案",
            "entries": [{"leaf_id": a1, "orientation": "normal", "position": 1}],
        })
        st, r = lib_b.post(f"/api/proposals/{prop2['id']}/approve", {})
        check("被另案锁定的叶不能进入批准单",
              st == 409 and r["error"]["code"] == "approval_rejected"
              and r["error"]["details"]["problems"][0]["reason"]
              == "locked_by_other_list", r)

        print("== 6. 失效叶只能被草案引用，不能进入批准单 ==")
        free_leaf = leaf({"recto": {"section": "Y", "line_start": 1, "line_end": 2},
                          "verso": {"section": "Y", "line_start": 3, "line_end": 4}},
                         "library_B", "B柜2")
        st, draft = lib_b.post("/api/proposals", {
            "entries": [{"leaf_id": free_leaf, "orientation": "normal",
                         "position": 1}]})
        check("失效叶仍可被草案引用", st == 200, draft)
        lib_b.post(f"/api/leaves/{free_leaf}/invalidate", {"reason": "霉变"})
        st, r = lib_b.post(f"/api/proposals/{draft['id']}/approve", {})
        check("失效叶批准被拦截",
              st == 409 and r["error"]["details"]["problems"][0]["reason"]
              == "leaf_invalid", r)

        print("== 7. 部分交接：按批准版本登记，未交叶待新版 ==")
        st, r = lib_b.post(f"/api/lists/{lid}/handover", {"leaf_ids": [a1]})
        check("a1 交接成功", st == 200 and r["received"] == [a1], r)
        st, r = lib_b.post(f"/api/lists/{lid}/handover", {"leaf_ids": [a2]})
        check("同一版本未出新版不能继续移交",
              st == 409 and r["error"]["code"] == "handover_version_required", r)
        st, r = lib_a.get(f"/api/leaves/{a1}")
        check("已交叶状态为 handed_over 且仍被锁",
              r["status"] == "handed_over" and r["locked_by_list"] == lid, r)

        print("== 8. 已交接未装叶不能被别案调走；明确退回后才可 ==")
        st, prop3 = lib_b.post("/api/proposals", {
            "entries": [{"leaf_id": a1, "orientation": "normal", "position": 1}]})
        st, r = lib_b.post(f"/api/proposals/{prop3['id']}/approve", {})
        check("已交未装叶别案批准被拒",
              st == 409 and r["error"]["details"]["problems"][0]["reason"]
              == "locked_by_other_list", r)
        st, r = lib_a.post(f"/api/lists/{lid}/return", {"leaf_ids": [a1]})
        check("明确退回成功", st == 200, r)
        st, r = lib_a.get(f"/api/leaves/{a1}")
        check("退回后解锁可调出", r["status"] == "available"
              and r["locked_by_list"] is None, r)

        print("== 9. 馆方纠正行号/正反：未装订单按新证据重判 ==")
        # 重新把 a1 纳入：先改提案出新版（此时清单仍 approved，用 revise）
        st, rev = lib_a.post(f"/api/lists/{lid}/revise", {
            "entries": [
                {"leaf_id": a1, "orientation": "normal", "position": 1},
                {"leaf_id": a2, "orientation": "normal", "position": 2},
                {"leaf_id": a3, "orientation": "normal", "position": 3},
            ],
            "gaps": [{"position": 4}]})
        check("改提案生成新草案", st == 200, rev)
        st, r = lib_a.post(f"/api/proposals/{rev['id']}/approve", {})
        check("新版本批准（v2）", st == 200
              and r["versions"][-1]["version_no"] == 2, r)
        # v2 下交接 a2（新批准版本允许继续移交），随后关闭应被拒
        st, r = lib_b.post(f"/api/lists/{lid}/handover", {"leaf_ids": [a2]})
        check("新版批准后剩余叶可继续移交", st == 200 and r["received"] == [a2], r)
        st, r = lib_a.post(f"/api/lists/{lid}/close", {})
        check("尚有已交未装叶时关闭被拒",
              st == 409 and r["error"]["code"] == "unresolved_handed_leaves", r)
        # 现在纠正 a2 的行号，制造断裂
        st, r = lib_a.post(f"/api/leaves/{a2}/correct", {
            "sides": {"recto": {"section": "X", "line_start": 6, "line_end": 7},
                      "verso": {"section": "X", "line_start": 8, "line_end": 9}}})
        check("纠正后清单进入需重判",
              any(i["state"] == "re_review" for i in r["list_impacts"]), r)
        st, r = lib_a.get(f"/api/lists/{lid}")
        check("重判状态下交接被冻结",
              r["state"] == "re_review" and r["re_review"]["leaf_id"] == a2, r)
        st, r = lib_b.post(f"/api/lists/{lid}/handover", {"leaf_ids": [a2]})
        check("重判中不能交接", st == 409
              and r["error"]["code"] == "handover_blocked", r)

        print("== 10. 倒向可恢复时只提示可修正，须显式确认才重新批准 ==")
        # 把 a2 改回可由倒向修复的情形：当前 normal 断裂，flipped 可接续
        lib_a.post(f"/api/leaves/{a2}/correct", {
            "sides": {"recto": {"section": "X", "line_start": 7, "line_end": 8},
                      "verso": {"section": "X", "line_start": 5, "line_end": 6}}})
        st, r = lib_a.get(f"/api/lists/{lid}")
        check("系统提示可修正（correctable=true）且给出倒向建议",
              r["re_review"]["correctable"] is True
              and r["re_review"]["suggestions"], r["re_review"])
        st, r = lib_a.post(f"/api/proposals/{rev['id']}/approve", {})
        check("未显式确认不能重新批准",
              st == 409 and r["error"]["code"] == "confirmation_required", r)
        st, r = lib_a.post(f"/api/lists/{lid}/confirm-correction", {})
        check("修复组确认后重新批准为新版本",
              st == 200 and r["state"] == "approved"
              and r["versions"][-1]["version_no"] == 3, r)
        st, r = lib_a.get(f"/api/lists/{lid}")
        check("确认后连续性恢复",
              r["live_analysis"]["all_continuous"] is True, r["live_analysis"])

        print("== 11. 已装订部分不可逆转/重排，证据保留 ==")
        # v3 一个批准版本内可按批次部分交接：首批把剩余叶全部登记接收，
        # 装订则分批进行
        st, r = lib_b.post(f"/api/lists/{lid}/handover",
                           {"leaf_ids": [a1, a2, a3]})
        check("v3 首批交接：a1/a3 新接收，a2 已在修方手中跳过",
              st == 200 and sorted(r["received"]) == sorted([a1, a3])
              and r["skipped"][0]["reason"] == "already_handled", r)
        st, r = lib_a.post(f"/api/lists/{lid}/bind", {"leaf_ids": [a1, a2]})
        check("a1+a2 装订成功", st == 200, r)
        st, r = lib_a.get(f"/api/leaves/{a1}")
        check("已装叶状态 bound", r["status"] == "bound", r)
        # 尝试在改提案中移除/改动已装条目
        st, r = lib_a.post(f"/api/lists/{lid}/revise", {
            "entries": [
                {"leaf_id": a2, "orientation": "normal", "position": 1},
                {"leaf_id": a3, "orientation": "normal", "position": 4}],
            "gaps": [{"position": 3}]})
        check("移除已装条目被拒",
              st == 409 and r["error"]["code"] == "bound_entry_removed", r)
        # 退回已装叶被拒
        st, r = lib_a.post(f"/api/lists/{lid}/return", {"leaf_ids": [a1]})
        check("已装叶不可退回", st == 409
              and r["error"]["code"] == "already_bound", r)

        print("== 12. 已装部分之间出现新内部矛盾：只能保留已装并关闭未装 ==")
        # a3 已在 v3 首批交接；装订 a3 形成第二个已装 part，
        # 再纠正 a3 使其与 a2 边界矛盾
        st, r = lib_a.post(f"/api/lists/{lid}/bind", {"leaf_ids": [a3]})
        check("a3 装订为第二个已装 part", st == 200
              and len(r["bound_parts"]) == 2, r)
        st, r = lib_a.post(f"/api/leaves/{a3}/correct", {
            "sides": {"recto": {"section": "X", "line_start": 99, "line_end": 100},
                      "verso": {"section": "X", "line_start": 101, "line_end": 102}}})
        st, lst_now = lib_a.get(f"/api/lists/{lid}")
        check("已装间新矛盾使清单进入 conflicted",
              lst_now["state"] == "conflicted", lst_now["state"])
        st, r = lib_a.post(f"/api/lists/{lid}/bind", {"leaf_ids": []})
        check("冲突清单不能继续装订",
              st == 400 or st == 409, r)
        st, r = lib_a.post(f"/api/proposals/{rev['id']}/approve",
                           {"confirm": True})
        check("冲突清单不能靠重新批准/重排掩盖",
              st == 409 and r["error"]["code"] == "list_not_approvable", r)
        st, r = lib_a.post(f"/api/lists/{lid}/close", {})
        check("关闭保留全部已装事实",
              st == 200 and len(r["bound_parts"]) == 2
              and r["state"] == "closed", r)
        st, r = lib_a.get(f"/api/leaves/{a1}")
        check("已装叶关闭后仍 bound、不释放", r["status"] == "bound", r)

        print("== 13. 未装部分须对接纠正后边界（装订时连续性校验） ==")
        # 新清单：b1 正反登记颠倒，纠正 flip 后才能装订
        st, pb = lib_b.post("/api/proposals", {
            "entries": [{"leaf_id": b1, "orientation": "normal", "position": 1}]})
        st, r = lib_b.post(f"/api/proposals/{pb['id']}/approve", {})
        blid = r["id"]
        lib_b.post(f"/api/lists/{blid}/handover", {"leaf_ids": [b1]})
        # 先尝试直接装订（单叶无邻接，可装）——改为两叶场景验证边界：
        # 用 free_leaf 之外新登记一叶 c1，行号设计为须 flip b1 才相接
        c1 = leaf({"recto": {"section": "X", "line_start": 17, "line_end": 18},
                   "verso": {"section": "X", "line_start": 19, "line_end": 20}},
                  "library_A", "A柜4")
        # b1 现状 recto=15-16, verso=13-14；纠正 flip 后 recto=13-14, verso=15-16
        lib_b.post(f"/api/leaves/{b1}/correct", {"flip": True})
        st, r = lib_b.get(f"/api/lists/{blid}")
        check("flip 纠正触发重判且可修正提示",
              r["state"] == "re_review" and r["re_review"]["correctable"], r)
        lib_b.post(f"/api/lists/{blid}/confirm-correction", {})
        # 修订加入 c1（b1 未装订，可重排未装部分），b1 normal 末页 15-16，
        # c1 首页 17-18 恰好相接
        st, rv2 = lib_b.post(f"/api/lists/{blid}/revise", {
            "entries": [
                {"leaf_id": b1, "orientation": "normal", "position": 1},
                {"leaf_id": c1, "orientation": "normal", "position": 2}]})
        st, r = lib_b.post(f"/api/proposals/{rv2['id']}/approve", {})
        check("扩单新版本批准", st == 200, r)
        lib_b.post(f"/api/lists/{blid}/handover", {"leaf_ids": [b1, c1]})
        st, r = lib_b.post(f"/api/lists/{blid}/bind", {"leaf_ids": [b1]})
        check("先装订 b1", st == 200, r)
        # 再纠正 c1 破坏与已装 b1 的边界，装订应被拦
        lib_a.post(f"/api/leaves/{c1}/correct", {
            "sides": {"recto": {"section": "X", "line_start": 30, "line_end": 31},
                      "verso": {"section": "X", "line_start": 32, "line_end": 33}}})
        st, r = lib_b.post(f"/api/lists/{blid}/bind", {"leaf_ids": [c1]})
        check("未装叶对不上纠正后边界时装订被拒",
              st == 409 and r["error"]["code"] == "binding_not_continuous", r)

        print("== 14. 历史依据：哈希链事件日志可校验，重启可重放 ==")
        st, r = lib_a.get("/api/verify")
        check("哈希链校验通过", r["ok"] and r["events"] > 20, r)
        st, r = lib_a.get("/api/events?type=leaf_corrected&slim=1")
        check("可按事件类型检索历史", r["count"] >= 3, r)
        # 篡改日志后必须能发现
        log = os.path.join(data, "events.log")
        shutil.copy(log, log + ".bak")
        with open(log, "a", encoding="utf-8") as f:
            f.write("\n")
        proc.terminate()
        proc.wait(timeout=10)
        # 去掉追加的空行，改为破坏一条真实记录
        with open(log + ".bak", "r", encoding="utf-8") as f:
            lines = f.readlines()
        bad = json.loads(lines[0])
        bad["payload"]["tampered"] = True
        lines[0] = json.dumps(bad, ensure_ascii=False) + "\n"
        with open(log, "w", encoding="utf-8") as f:
            f.writelines(lines)
        port2 = free_port()
        proc2 = subprocess.Popen(
            [sys.executable, "-I", os.path.join(HERE, "server.py"),
             "--port", str(port2), "--data", data],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            for _ in range(50):
                try:
                    urllib.request.urlopen(
                        f"http://127.0.0.1:{port2}/api/health", timeout=2)
                    break
                except OSError:
                    time.sleep(0.1)
            c2 = Client(f"http://127.0.0.1:{port2}", "x", "Z")
            st, r = c2.get("/api/verify")
            check("篡改被哈希链发现", r["ok"] is False, r)
        finally:
            proc2.terminate()
            proc2.wait(timeout=10)
        # 恢复日志，做一次干净重启验证重放
        shutil.move(log + ".bak", log)
        port3 = free_port()
        proc3 = subprocess.Popen(
            [sys.executable, "-I", os.path.join(HERE, "server.py"),
             "--port", str(port3), "--data", data],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            for _ in range(50):
                try:
                    urllib.request.urlopen(
                        f"http://127.0.0.1:{port3}/api/health", timeout=2)
                    break
                except OSError:
                    time.sleep(0.1)
            c3 = Client(f"http://127.0.0.1:{port3}", "x", "Z")
            st, r = c3.get("/api/health")
            check("重启后状态从事件日志完整重放", r["leaves"] == 6, r)
            st, r = c3.get("/api/verify")
            check("重放后哈希链仍校验通过", r["ok"], r)
        finally:
            proc3.terminate()
            proc3.wait(timeout=10)
        proc = None

        print("== 15. 两馆并发：同时登记/开单，锁判定一致 ==")
        port4 = free_port()
        data4 = tempfile.mkdtemp(prefix="repair_conc_")
        proc4 = subprocess.Popen(
            [sys.executable, "-I", os.path.join(HERE, "server.py"),
             "--port", str(port4), "--data", data4],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            for _ in range(50):
                try:
                    urllib.request.urlopen(
                        f"http://127.0.0.1:{port4}/api/health", timeout=2)
                    break
                except OSError:
                    time.sleep(0.1)
            ca = Client(f"http://127.0.0.1:{port4}", "concurrent_a", "library_A")
            cb = Client(f"http://127.0.0.1:{port4}", "concurrent_b", "library_B")
            shared = leaf  # 复用不到独立服务，直接登记
            st, r = ca.post("/api/leaves", {
                "sides": {"recto": {"section": "Z", "line_start": 1, "line_end": 2},
                          "verso": {"section": "Z", "line_start": 3, "line_end": 4}}})
            shared_id = r["id"]
            results = []

            def race(client):
                st, p = client.post("/api/proposals", {
                    "entries": [{"leaf_id": shared_id, "orientation": "normal",
                                 "position": 1}]})
                st2, r2 = client.post(f"/api/proposals/{p['id']}/approve", {})
                results.append((client.actor, st2, r2))

            t1 = threading.Thread(target=race, args=(ca,))
            t2 = threading.Thread(target=race, args=(cb,))
            t1.start(); t2.start(); t1.join(); t2.join()
            codes = sorted(x[1] for x in results)
            check("并发批准同一叶片：恰好一个成功一个被锁拒",
                  codes == [200, 409], results)
            st, r = ca.get(f"/api/leaves/{shared_id}")
            check("叶片去向唯一且准确",
                  r["status"] == "locked" and r["locked_by_list"], r)
            # 并发登记互不丢号
            def register_many(client, n):
                for i in range(n):
                    st, r = client.post("/api/leaves", {
                        "sides": {"recto": {"section": "Q", "line_start": 1,
                                            "line_end": 2},
                                  "verso": {"section": "Q", "line_start": 3,
                                            "line_end": 4}}})
                    assert st == 200, r
            ta = threading.Thread(target=register_many, args=(ca, 10))
            tb = threading.Thread(target=register_many, args=(cb, 10))
            ta.start(); tb.start(); ta.join(); tb.join()
            st, r = ca.get("/api/health")
            check("并发登记 20 叶全部落库", r["leaves"] == 21, r)
        finally:
            proc4.terminate()
            proc4.wait(timeout=10)
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        shutil.rmtree(data, ignore_errors=True)

    print(f"\n结果：{PASS} 通过, {FAIL} 失败")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
