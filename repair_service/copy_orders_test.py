#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
复制订单 + 送印 / 撤回 / 开印交错 端到端自测（真实 HTTP，两端独立进程）。
用法： python3 copy_orders_test.py
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
PASS, FAIL = 0, 0
PURPOSE = "馆际复制-研究用"


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        print(f"  ✗ {name} {detail}")


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Client:
    def __init__(self, base, actor="curator", library="library_A"):
        self.base, self.actor, self.library = base, actor, library

    def call(self, method, path, body=None):
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self.base + path, data=data, method=method,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def post(self, path, body=None):
        body = dict(body or {}, actor=self.actor, library=self.library)
        return self.call("POST", path, body)

    def get(self, path):
        return self.call("GET", path)


class Director:
    def __init__(self, port, data, print_url=""):
        self.port, self.data, self.print_url = port, data, print_url
        self.proc = None

    def start(self):
        cmd = [sys.executable, "-I", os.path.join(HERE, "server.py"),
               "--port", str(self.port), "--data", self.data]
        if self.print_url:
            cmd += ["--print-url", self.print_url]
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, text=True)
        for _ in range(80):
            try:
                urllib.request.urlopen(
                    f"http://127.0.0.1:{self.port}/api/health", timeout=2)
                return f"http://127.0.0.1:{self.port}"
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("馆务端未启动")

    def stop(self):
        if self.proc:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            self.proc = None


class Printer:
    def __init__(self, port, data):
        self.port, self.data = port, data
        self.proc = None

    def start(self):
        self.proc = subprocess.Popen(
            [sys.executable, "-I", os.path.join(HERE, "print_service.py"),
             "--port", str(self.port), "--data", self.data],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        for _ in range(80):
            try:
                urllib.request.urlopen(
                    f"http://127.0.0.1:{self.port}/api/health", timeout=2)
                return f"http://127.0.0.1:{self.port}"
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("印务端未启动")

    def stop(self):
        if self.proc:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            self.proc = None


def build_reader(A, B):
    """两馆各出自己的叶，装订成一条清单，建出版读本 v1。"""
    a1 = A.post("/api/leaves", {
        "sides": {"recto": {"section": "X", "line_start": 1, "line_end": 2},
                  "verso": {"section": "X", "line_start": 3, "line_end": 4}},
        "photo": {"uri": "file://a1.jpg"}})[1]["id"]
    a2 = A.post("/api/leaves", {
        "sides": {"recto": {"section": "X", "line_start": 5, "line_end": 6},
                  "verso": {"section": "X", "line_start": 7, "line_end": 8}}})[1]["id"]
    b1 = B.post("/api/leaves", {
        "sides": {"recto": {"section": "X", "line_start": 9, "line_end": 10},
                  "verso": {"section": "X", "line_start": 11, "line_end": 12}}})[1]["id"]
    st, prop = A.post("/api/proposals", {"entries": [
        {"leaf_id": a1, "orientation": "normal", "position": 1},
        {"leaf_id": a2, "orientation": "normal", "position": 2},
        {"leaf_id": b1, "orientation": "normal", "position": 3}]})
    st, lst = A.post(f"/api/proposals/{prop['id']}/approve", {})
    lid = lst["id"]
    A.post(f"/api/lists/{lid}/handover", {"leaf_ids": [a1, a2, b1]})
    A.post(f"/api/lists/{lid}/bind", {"leaf_ids": [a1, a2, b1]})
    entries = [e["entry_id"] for e in lst["versions"][-1]["entries"]]
    st, reader = A.post("/api/readers", {
        "list_id": lid, "manifest": "COPY-1", "title": "复制用读本",
        "entry_ids": entries, "pages": [
            {"entry_id": entries[0],
             "sides": {"recto": ["X 1", "X 2"], "verso": ["X 3", "X 4"]}},
            {"entry_id": entries[1],
             "sides": {"recto": ["X 5", "X 6"], "verso": ["X 7", "X 8"]}},
            {"entry_id": entries[2],
             "sides": {"recto": ["X 9", "X 10"], "verso": ["X 11", "X 12"]}},
        ]})
    pages = {p["ordinal"]: p for p in reader["versions"][0]["pages"]}
    return reader["id"], {i: pages[i]["page_id"] for i in pages}, lst


def main():
    dport, pport = free_port(), free_port()
    ddata = tempfile.mkdtemp(prefix="copy_dir_")
    pdata = tempfile.mkdtemp(prefix="copy_prt_")
    printer = Printer(pport, pdata)
    printer.start()
    pbase = f"http://127.0.0.1:{pport}"
    P = Client(pbase, "print_op", "print_shop")
    director = Director(dport, ddata, pbase)
    base = director.start()
    A = Client(base, "curator_a", "library_A")
    B = Client(base, "curator_b", "library_B")
    try:
        # ---------------------------------------------------------------- 1
        print("== 1. 读本与许可登记：仅来源馆可登记本馆页 ==")
        rid, pids, _lst = build_reader(A, B)
        st, lic1 = A.post("/api/licenses", {
            "license_id": "L1_multi", "reader_id": rid, "version_no": 1,
            "purpose": PURPOSE, "total_units": 4,
            "pages": [pids[1], pids[2]]})
        check("A 馆登记覆盖自有两页的许可",
              st == 200 and lic1["withdrawal_state"] == "none"
              and lic1["total_units"] == 4, lic1)
        st, bad = A.post("/api/licenses", {
            "reader_id": rid, "version_no": 1, "purpose": PURPOSE,
            "total_units": 2, "pages": [pids[5]]})
        check("不能为别馆来源页登记许可",
              st == 409 and bad["error"]["code"] == "page_other_library", bad)
        st, bad2 = A.post("/api/licenses", {
            "reader_id": rid, "version_no": 1, "purpose": PURPOSE,
            "total_units": 0, "pages": [pids[1]]})
        check("总页次必须是正整数",
              st == 400 and bad2["error"]["code"] == "bad_number", bad2)
        A.post("/api/licenses", {
            "license_id": "L2_p1", "reader_id": rid, "version_no": 1,
            "purpose": PURPOSE, "total_units": 4, "pages": [pids[1]]})

        # ---------------------------------------------------------------- 2
        print("== 2. 订单保留与候补：先到先得，配不齐整笔候补 ==")
        st, o1 = A.post("/api/orders", {
            "order_id": "O1", "reader_id": rid, "version_no": 1,
            "purpose": PURPOSE,
            "pages": [{"page_id": pids[1], "copies": 4},
                      {"page_id": pids[2], "copies": 4}]})
        check("首单可配齐并给出逐页许可搭配",
              st == 200 and not o1["waitlisted"]
              and o1["reservations"] and o1["in_flight_copies"] == 0
              and o1["pending_copies"] == 8, o1)
        st, o2 = A.post("/api/orders", {
            "order_id": "O2", "reader_id": rid, "version_no": 1,
            "purpose": PURPOSE, "pages": [{"page_id": pids[1], "copies": 4}]})
        check("第二单配不齐则整笔余量候补",
              st == 200 and o2["waitlisted"] and o2["reservations"] == [], o2)
        st, dup = A.post("/api/orders", {
            "order_id": "O2", "reader_id": rid, "version_no": 1,
            "purpose": PURPOSE, "pages": [{"page_id": pids[1], "copies": 1}]})
        check("订单编号不可复用", st == 409, dup)

        # ---------------------------------------------------------------- 3
        print("== 3. 新许可到达后重新判定候补，较早订单搭配可调整 ==")
        A.post("/api/licenses", {
            "license_id": "L3_p2", "reader_id": rid, "version_no": 1,
            "purpose": PURPOSE, "total_units": 4, "pages": [pids[2]]})
        st, o2b = A.get("/api/orders/O2")
        check("补入 p2 许可后候补订单获保留",
              not o2b["waitlisted"] and sum(
                  r["copies"] for r in o2b["reservations"]) == 4, o2b)
        st, o1b = A.get("/api/orders/O1")
        p2_lics = {r["license_id"] for r in o1b["reservations"]
                   if r["page_id"] == pids[2]}
        check("较早订单的 p2 搭配改为新许可（未减少页次）",
              p2_lics == {"L3_p2"}
              and sum(r["copies"] for r in o1b["reservations"]) == 8,
              o1b["reservations"])
        st, lic1b = A.get("/api/licenses/L1_multi")
        check("许可视图给出占额/保留/尚未承诺页次",
              lic1b["used_units"] == 0 and lic1b["held_units"] == 0
              and lic1b["reserved_units"] > 0
              and lic1b["uncommitted_units"] >= 0, lic1b)

        # ---------------------------------------------------------------- 4
        print("== 4. 送印：从保留余量取页次，幂等重送、改请求拒绝 ==")
        res_o1 = {(r["page_id"], r["license_id"]): r["copies"]
                  for r in o1b["reservations"]}
        p1_keys = [k for k in res_o1 if k[0] == pids[1]]
        p2_keys = [k for k in res_o1 if k[0] == pids[2]]
        check("保留配额按页给出可用许可搭配",
              p1_keys and p2_keys and sum(res_o1.values()) == 8, o1b)
        pick = []
        take1 = min(2, res_o1[p1_keys[0]])
        pick.append({"page_id": p1_keys[0][0],
                     "license_id": p1_keys[0][1], "copies": take1})
        take2 = min(1, res_o1[p2_keys[0]])
        pick.append({"page_id": p2_keys[0][0],
                     "license_id": p2_keys[0][1], "copies": take2})
        pick_lics = {k[1] for k in (p1_keys[0], p2_keys[0])}
        pick_total = take1 + take2
        st, bt1 = A.post("/api/orders/O1/batches", {
            "batch_no": "B1", "items": pick})
        check("批次进入印务队列并占额",
              st == 200 and bt1["state"] == "queued"
              and bt1["progress"]["started"] is False, bt1)
        check("批次逐页记录许可归属",
              {x["license_id"] for x in bt1.get("licenses", [])} ==
              pick_lics, bt1.get("licenses"))
        st, bt1b = A.post("/api/orders/O1/batches", {
            "batch_no": "B1", "items": pick})
        check("同号同请求重送返回原批次且不重复占额",
              st == 200 and bt1b["idempotent_replay"]
              and bt1b["state"] == "queued", bt1b)
        st, bt1bad = A.post("/api/orders/O1/batches", {
            "batch_no": "B1", "items": [
                {"page_id": pick[0]["page_id"],
                 "license_id": pick[0]["license_id"],
                 "copies": pick[0]["copies"] + 1}]})
        check("同号改请求内容被拒",
              st == 409 and bt1bad["error"]["code"] == "batch_no_reused",
              bt1bad)
        st, over = A.post("/api/orders/O1/batches", {
            "batch_no": "B-over", "items": [
                {"page_id": pids[1], "license_id": "L2_p1", "copies": 5}]})
        check("超出该单已保留配额被拒",
              st == 409 and over["error"]["code"] ==
              "batch_exceeds_reservation", over)
        o1now = A.get("/api/orders/O1")[1]
        check("订单在途页次与余量同步",
              o1now["in_flight_copies"] == pick_total
              and o1now["pending_copies"] == 8 - pick_total, o1now)

        # ---------------------------------------------------------------- 5
        print("== 5. 印务端整批开印：永久扣额；停印/撤回晚到均不改变 ==")
        st, pr = P.post("/api/batches/B1/start", {})
        check("印务端直接开印成功", st == 200 and pr["state"] == "printed", pr)
        st, rep = A.post("/api/print/reconcile", {})
        check("馆务端对账后确认开印",
              st == 200 and A.get("/api/orders/O1")[1]["printed_copies"]
              == pick_total, rep)
        st, stop_late = A.post("/api/print/batches/B1/stop", {})
        check("开印后停印请求不生效（仍为已印）",
              st == 200 and stop_late["state"] == "printed", stop_late)
        st, cancel_late = P.post("/api/batches/B1/cancel", {})
        check("印务端先开印，晚到停印被拒",
              st == 409 and cancel_late["error"]["code"] ==
              "batch_already_printed", cancel_late)
        p1_lic = p1_keys[0][1]
        st, lic_used = A.get(f"/api/licenses/{p1_lic}")
        check("许可已印扣额与在途占额可核对",
              lic_used["used_units"] == take1
              and lic_used["held_units"] == 0
              and lic_used["used_units"] <= lic_used["total_units"],
              lic_used)

        # ---------------------------------------------------------------- 6
        print("== 6. 撤回：先停掉排队批次，页次退回；已停印不重排队 ==")
        st, b2 = A.post("/api/orders/O1/batches", {
            "batch_no": "B2", "items": [
                {"page_id": pids[2], "license_id": "L3_p2", "copies": 2}]})
        check("第二批排队", st == 200 and b2["state"] == "queued", b2)
        st, wd = A.post("/api/licenses/L3_p2/withdraw", {})
        check("撤回即时停印相关排队批次并生效",
              st == 200 and wd["withdrawal_state"] == "effective", wd)
        st, b2b = A.get("/api/print/batches/B2")
        check("相关批次已停印", b2b["state"] == "cancelled", b2b)
        o1c = A.get("/api/orders/O1")[1]
        check("停印页次退回订单待印",
              o1c["in_flight_copies"] == 0 and o1c["pending_copies"] == 5,
              o1c)
        st, reB2 = A.post("/api/orders/O1/batches", {
            "batch_no": "B2", "items": [
                {"page_id": pids[2], "license_id": "L3_p2", "copies": 2}]})
        check("已停印批次同号重送不会重新排队",
              st == 200 and reB2["state"] == "cancelled", reB2)
        st, newlic = A.post("/api/orders/O1/batches", {
            "batch_no": "B2-new", "items": [
                {"page_id": pids[2], "license_id": "L3_p2", "copies": 2}]})
        check("撤回受理后不得再登记新批次用该许可",
              st == 409 and newlic["error"]["code"] == "license_withdrawing",
              newlic)
        st, o2c = A.get("/api/orders/O2")
        check("撤回落定后候补重新判定（O2 仍可保留）",
              not o2c["waitlisted"], o2c)
        st, acc = A.get("/api/copy-accounting")
        check("同一时点账目自洽（订单余量/占额/已印对得上）",
              st == 200 and acc["consistent"] is True, acc)

        # ---------------------------------------------------------------- 7
        print("== 7. 开印先于撤回：保留原扣额与逐页归属 ==")
        st, lic_b = B.post("/api/licenses", {
            "license_id": "LB5", "reader_id": rid, "version_no": 1,
            "purpose": PURPOSE, "total_units": 6, "pages": [pids[5]]})
        st, o3 = A.post("/api/orders", {
            "order_id": "O3", "reader_id": rid, "version_no": 1,
            "purpose": PURPOSE, "pages": [{"page_id": pids[5], "copies": 6}]})
        st, b3 = A.post("/api/orders/O3/batches", {
            "batch_no": "B3", "items": [
                {"page_id": pids[5], "license_id": "LB5", "copies": 6}]})
        check("B 馆许可与 A 馆订单合用", st == 200 and b3["state"] == "queued", b3)
        P.post("/api/batches/B3/start", {})
        st, wdB = B.post("/api/licenses/LB5/withdraw", {})
        check("撤回时印务端已开印：批次保持已印，许可可生效",
              st == 200 and wdB["withdrawal_state"] == "effective",
              wdB)
        st, b3b = A.get("/api/print/batches/B3")
        check("开印结论保留逐页归属", b3b["state"] == "printed"
              and b3b["licenses"][0]["license_id"] == "LB5"
              and b3b["licenses"][0]["copies"] == 6, b3b)
        st, licb = A.get("/api/licenses/LB5")
        check("撤回不退还已开印扣额", licb["used_units"] == 6
              and licb["free_units"] == 0, licb)

        # ---------------------------------------------------------------- 8
        print("== 8. 印务端不可达：占额保持，恢复后收敛 ==")
        director.stop()
        dead = f"http://127.0.0.1:{free_port()}"
        director = Director(dport, ddata, dead)
        base = director.start()
        A = Client(base, "curator_a", "library_A")
        B = Client(base, "curator_b", "library_B")
        st, licA4 = A.post("/api/licenses", {
            "license_id": "LA4", "reader_id": rid, "version_no": 1,
            "purpose": PURPOSE, "total_units": 4, "pages": [pids[3]]})
        st, o4 = A.post("/api/orders", {
            "order_id": "O4", "reader_id": rid, "version_no": 1,
            "purpose": PURPOSE, "pages": [{"page_id": pids[3], "copies": 4}]})
        st, b4 = A.post("/api/orders/O4/batches", {
            "batch_no": "B4", "items": [
                {"page_id": pids[3], "license_id": "LA4", "copies": 4}]})
        check("印务不可达时批次仍占额并显式标记",
              st == 200 and b4["state"] == "pending"
              and b4.get("print_reachable") is False, b4)
        st, wd4 = A.post("/api/licenses/LA4/withdraw", {})
        check("不可达时撤回显示处理中",
              st == 200 and wd4["withdrawal_state"] == "processing", wd4)
        check("处理中仍保持占额",
              A.get("/api/licenses/LA4")[1]["held_units"] == 4)
        director.stop()
        director = Director(dport, ddata, pbase)
        base = director.start()
        A = Client(base, "curator_a", "library_A")
        B = Client(base, "curator_b", "library_B")
        st, rec = A.post("/api/print/reconcile", {})
        st, wd4b = A.get("/api/licenses/LA4")
        check("恢复通信后撤回收敛为生效",
              wd4b["withdrawal_state"] == "effective", wd4b)
        st, b4b = A.get("/api/print/batches/B4")
        check("恢复后查实停印结果",
              st == 200 and b4b.get("state") == "cancelled", b4b)

        # ---------------------------------------------------------------- 9
        print("== 9. 停印先到、原送印请求迟到/重送：绝不重排队 ==")
        st, lic5 = A.post("/api/licenses", {
            "license_id": "LA5", "reader_id": rid, "version_no": 1,
            "purpose": PURPOSE, "total_units": 3, "pages": [pids[4]]})
        st, o5 = A.post("/api/orders", {
            "order_id": "O5", "reader_id": rid, "version_no": 1,
            "purpose": PURPOSE, "pages": [{"page_id": pids[4], "copies": 3}]})
        director.stop()
        director = Director(dport, ddata, dead)
        base = director.start()
        A = Client(base, "curator_a", "library_A")
        st, b5 = A.post("/api/orders/O5/batches", {
            "batch_no": "B5", "items": [
                {"page_id": pids[4], "license_id": "LA5", "copies": 3}]})
        check("送印请求尚未到达印务端", st == 200 and b5["state"] == "pending", b5)
        st, stopreq = A.post("/api/print/batches/B5/stop", {})
        check("馆务端停印请求暂存（不可达）",
              st == 200 and stopreq["state"] == "pending"
              and stopreq["cancel_requested"] is True, stopreq)
        # 印务端先收到停印（墓碑），送印请求更晚
        st, tomb = P.post("/api/batches/B5/cancel", {})
        check("印务端先立停印墓碑",
              st == 200 and tomb["state"] == "cancelled"
              and tomb["tombstone"] is True, tomb)
        st, late = P.post("/api/batches", {
            "batch_no": "B5", "order_id": "O5",
            "items": [{"page_id": pids[4], "copies": 3}]})
        check("迟到的送印请求不得重新排队",
              st == 200 and late["state"] == "cancelled", late)
        director.stop()
        director = Director(dport, ddata, pbase)
        base = director.start()
        A = Client(base, "curator_a", "library_A")
        st, rec5 = A.post("/api/print/reconcile", {})
        st, b5b = A.get("/api/print/batches/B5")
        check("恢复后收敛为已停印", b5b["state"] == "cancelled", b5b)
        o5now = A.get("/api/orders/O5")[1]
        check("停印页次退回待印且不再占额",
              o5now["in_flight_copies"] == 0
              and o5now["pending_copies"] == 3, o5now)
        st, re5 = A.post("/api/orders/O5/batches", {
            "batch_no": "B5", "items": [
                {"page_id": pids[4], "license_id": "LA5", "copies": 3}]})
        check("重送同号仍是已停印", st == 200
              and re5["state"] == "cancelled", re5)
        st, acc2 = A.get("/api/copy-accounting")
        check("交错后账目仍自洽",
              acc2["consistent"] is True, acc2["problems"])

        # ---------------------------------------------------------------- 10
        print("== 10. 两端重启：已确认历史不变，重送不改变结论 ==")
        director.stop()
        printer.stop()
        printer.start()
        director = Director(dport, ddata, pbase)
        base = director.start()
        A = Client(base, "curator_a", "library_A")
        A.post("/api/print/reconcile", {})
        st, b1r = A.get("/api/print/batches/B1")
        check("重启后已印批次结论与扣额不变",
              b1r["state"] == "printed"
              and sum(x["copies"] for x in b1r["licenses"]) ==
              take1 + take2, b1r)
        st, b2r = A.get("/api/print/batches/B2")
        check("重启后已停印批次结论不变", b2r["state"] == "cancelled", b2r)
        st, re1 = A.post("/api/orders/O1/batches", {
            "batch_no": "B1", "items": pick})
        check("重启后重送已印批次返回原结论且不占额",
              st == 200 and re1["state"] == "printed"
              and re1["idempotent_replay"], re1)
        st, acc3 = A.get("/api/copy-accounting")
        check("重启后两端账目仍互相对得上",
              acc3["consistent"] is True, acc3["problems"])
        st, vd = A.get("/api/verify")
        check("馆务哈希链仍通过", vd["ok"] is True, vd)
        st, vp = P.get("/api/verify")
        check("印务哈希链仍通过", vp["ok"] is True, vp)

        # ---------------------------------------------------------------- 11
        print("== 11. 新出版版本不改既有订单底本，也不继承旧版许可 ==")
        pids_now = pids
        st, er = A.post("/api/errata", {
            "reader_id": rid, "base_version": 1,
            "operations": [{"op": "replace",
                            "target": {"page": pids_now[1], "line_start": 1,
                                       "line_end": 1},
                            "lines": ["X 1（勘正）"]}]})
        A.post(f"/api/errata/{er['id']}/sign", {"library": "library_A"})
        B.post(f"/api/errata/{er['id']}/sign", {"library": "library_B"})
        st, pub = A.post("/api/errata/publish", {
            "reader_id": rid, "publication_no": "PUB-COPY-1",
            "erratum_ids": [er["id"]]})
        check("读本出版新版本", st == 200 and pub["version_no"] == 2, pub)
        o1r = A.get("/api/orders/O1")[1]
        check("既有订单底本仍为原出版版",
              o1r["version_no"] == 1, o1r["version_no"])
        st, licnew = A.post("/api/licenses", {
            "license_id": "L-new-edition", "reader_id": rid,
            "version_no": 2, "purpose": PURPOSE, "total_units": 2,
            "pages": [pids_now[1]]})
        check("新版本可另行登记新许可", st == 200
              and licnew["version_no"] == 2, licnew)
        st, old = A.post("/api/orders", {
            "reader_id": rid, "version_no": 2, "purpose": PURPOSE,
            "pages": [{"page_id": pids_now[1], "copies": 5}]})
        check("旧版许可不被新版本订单继承（超量候补或拒绝）",
              st == 200 and old["waitlisted"], old)
        st, mix = A.post("/api/orders", {
            "order_id": "O6", "reader_id": rid, "version_no": 1,
            "purpose": PURPOSE,
            "pages": [{"page_id": pids_now[1], "copies": 5}]})
        check("旧版订单仍只能配旧版许可（新版许可不参与）",
              st == 200
              and "L-new-edition" not in
              {r["license_id"] for r in mix["reservations"]}, mix)
    finally:
        director.stop()
        printer.stop()
        shutil.rmtree(ddata, ignore_errors=True)
        shutil.rmtree(pdata, ignore_errors=True)

    print(f"\n结果：{PASS} 通过, {FAIL} 失败")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
