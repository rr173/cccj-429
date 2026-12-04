#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
数字展陈 + 离线分馆服务 端到端自测。

覆盖：
  1. 馆务发布分馆展位展稿（有序 读本/出版版/页），引用冻结版次，
     后来的勘误新版不改变已发布展稿底本；非法引用拒绝；
  2. 来源馆只能给自己来源的页登记分时授权（UTC [起,止)，含起不含止），
     时间窗校验、越权拒绝、提前撤回、多授权覆盖同一页；
  3. 分馆两条通道分离：状态快照（单调 state_seq，防乱序/并行/迟到）与
     单页正文下载（失败/分次/重送/指纹校验/展稿键隔离）；
  4. 最新稿正文齐全且每页有有效授权才整体替换启用稿；等待期旧稿继续或隐藏；
  5. 授权到期按本地状态+当前时间隐藏；续发/撤回同步后立即反映（正文通道
     中断也一样）；授权恢复后已启用原稿恢复；
  6. 撤下展位终结此前所有展稿资格（撤下屏障 seq），撤后新稿才可启用；
     新稿启用后失权不回退旧稿；只有已同步最新稿可新启用；各展位独立；
  7. 分馆/馆务分别重启后持久状态与已启用展稿不变；馆务不可达时分馆继续
     展示，失败同步不破坏本地状态；哈希链校验；
  8. 纯逻辑状态机：乱序快照拒绝、时间边界、混版正文拒绝、重启重放。

用法： python3 exhibit_test.py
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
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import branch_service as bs  # noqa: E402  仅用于进程外纯逻辑状态机测试

PASS, FAIL = 0, 0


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


def iso_sec(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def long_window():
    now = datetime.now(timezone.utc)
    return iso_sec(now - timedelta(hours=1)), iso_sec(now + timedelta(hours=24))


def short_window(seconds=4):
    now = datetime.now(timezone.utc)
    return iso_sec(now - timedelta(seconds=1)), \
        iso_sec(now + timedelta(seconds=seconds))


def wait_health(base, timeout=12):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(base + "/api/health", timeout=2) as r:
                if r.status == 200:
                    return True
        except OSError:
            time.sleep(0.1)
    return False


class Client:
    def __init__(self, base, actor=None, library=None):
        self.base, self.actor, self.library = base, actor, library

    def call(self, method, path, body=None, timeout=20):
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self.base + path, data=data, method=method,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, json.loads(r.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as e:
            try:
                payload = json.loads(e.read().decode("utf-8") or "{}")
            except json.JSONDecodeError:
                payload = {"error": {"code": "bad_response"}}
            return e.code, payload

    def post(self, path, body=None):
        b = {}
        if self.actor:
            b["actor"] = self.actor
        if self.library:
            b["library"] = self.library
        if body:
            b.update(body)
        return self.call("POST", path, b)

    def get(self, path):
        return self.call("GET", path)


class ServiceProc:
    def __init__(self, script, port, data, extra=None):
        self.script, self.port, self.data = script, port, data
        self.extra = extra or []
        self.proc = None

    def start(self):
        cmd = [sys.executable, "-I", os.path.join(HERE, self.script),
               "--port", str(self.port), "--data", self.data] + self.extra
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, text=True)
        base = f"http://127.0.0.1:{self.port}"
        if not wait_health(base):
            out = ""
            try:
                out = self.proc.stdout.read(4000) if self.proc.stdout else ""
            except Exception:
                pass
            raise RuntimeError(f"{self.script} 未启动:\n{out}")
        return base

    def stop(self):
        if self.proc:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
            self.proc = None

    def restart(self):
        self.stop()
        time.sleep(0.3)
        return self.start()


class FaultProxy:
    """
    夹在分馆与馆务之间的故障代理：可只让正文通道失败（状态通道照常），
    并统计正文请求次数，用于模拟传输失败/重送与通道分离。
    """

    def __init__(self, target_port):
        self.target = f"http://127.0.0.1:{target_port}"
        self.ctrl = {"content_down": False, "state_delay": 0.0}
        self.content_hits = 0
        self.lock = threading.Lock()
        self.port = free_port()

        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _handle(self):
                parsed = urlparse(self.path)
                is_content = parsed.path.startswith(
                    "/api/exhibit-sync/content/")
                if is_content and outer.ctrl["content_down"]:
                    with outer.lock:
                        outer.content_hits += 1
                    body = json.dumps({"error": {
                        "code": "proxy_content_down",
                        "message": "故障代理：正文通道暂时中断"}}).encode()
                    self.send_response(503)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if outer.ctrl["state_delay"]:
                    time.sleep(outer.ctrl["state_delay"])
                length = int(self.headers.get("Content-Length") or 0)
                data = self.rfile.read(length) if length else None
                req = urllib.request.Request(
                    outer.target + self.path, data=data, method=self.command,
                    headers={"Content-Type":
                             self.headers.get("Content-Type",
                                              "application/json")})
                try:
                    with urllib.request.urlopen(req, timeout=15) as r:
                        out = r.read()
                        status, ctype = r.status, \
                            r.headers.get("Content-Type", "application/json")
                except urllib.error.HTTPError as e:
                    out = e.read()
                    status = e.code
                    ctype = e.headers.get("Content-Type", "application/json")
                except OSError as exc:
                    out = json.dumps({"error": {
                        "code": "proxy_upstream_failed",
                        "message": str(exc)}}).encode()
                    status, ctype = 502, "application/json"
                if is_content:
                    with outer.lock:
                        outer.content_hits += 1
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def do_GET(self):
                self._handle()

            def do_POST(self):
                self._handle()

        self.httpd = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                      daemon=True)
        self.thread.start()

    @property
    def base(self):
        return f"http://127.0.0.1:{self.port}"

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def build_reader(MA, MB):
    """两馆各出叶、装订、建 6 页读本 v1；返回 (reader_id, ordinal->page_id)。"""
    a1 = MA.post("/api/leaves", {
        "sides": {"recto": {"section": "X", "line_start": 1, "line_end": 2},
                  "verso": {"section": "X", "line_start": 3, "line_end": 4}},
        "photo": {"uri": "file://a1.jpg"}})[1]["id"]
    a2 = MA.post("/api/leaves", {
        "sides": {"recto": {"section": "X", "line_start": 5, "line_end": 6},
                  "verso": {"section": "X", "line_start": 7, "line_end": 8}}})[1]["id"]
    b1 = MB.post("/api/leaves", {
        "sides": {"recto": {"section": "X", "line_start": 9, "line_end": 10},
                  "verso": {"section": "X", "line_start": 11, "line_end": 12}}})[1]["id"]
    st, prop = MA.post("/api/proposals", {"entries": [
        {"leaf_id": a1, "orientation": "normal", "position": 1},
        {"leaf_id": a2, "orientation": "normal", "position": 2},
        {"leaf_id": b1, "orientation": "normal", "position": 3}]})
    st, lst = MA.post(f"/api/proposals/{prop['id']}/approve", {})
    lid = lst["id"]
    MA.post(f"/api/lists/{lid}/handover", {"leaf_ids": [a1, a2, b1]})
    MA.post(f"/api/lists/{lid}/bind", {"leaf_ids": [a1, a2, b1]})
    entries = [e["entry_id"] for e in lst["versions"][-1]["entries"]]
    st, reader = MA.post("/api/readers", {
        "list_id": lid, "manifest": "EXHIBIT-1", "title": "宋元读本合璧",
        "entry_ids": entries, "pages": [
            {"entry_id": entries[0],
             "sides": {"recto": ["X 1", "X 2"], "verso": ["X 3", "X 4"]}},
            {"entry_id": entries[1],
             "sides": {"recto": ["X 5", "X 6"], "verso": ["X 7", "X 8"]}},
            {"entry_id": entries[2],
             "sides": {"recto": ["X 9", "X 10"], "verso": ["X 11", "X 12"]}}]})
    assert st == 200, reader
    pages = reader["versions"][0]["pages"]
    pids = {p["ordinal"]: p["page_id"] for p in pages}
    return reader["id"], pids


def main():
    root = tempfile.mkdtemp(prefix="exhibit_test_")
    mdata = os.path.join(root, "museum_data")
    bdata = os.path.join(root, "branch_data")
    mport, bport = free_port(), free_port()
    museum = ServiceProc("server.py", mport, mdata,
                         extra=["--host", "127.0.0.1"])
    branch = None
    proxy = None
    try:
        mbase = museum.start()
        proxy = FaultProxy(mport)
        branch = ServiceProc("branch_service.py", bport, bdata, extra=[
            "--branch-id", "branch_west",
            "--museum-url", proxy.base, "--sync-timeout", "5"])
        bbase = branch.start()

        M = Client(mbase, actor="museum_curator")
        MA = Client(mbase, actor="curator_a", library="library_A")
        MB = Client(mbase, actor="curator_b", library="library_B")
        BR = Client(bbase, actor="branch_tester")

        # ================================================================ 1
        print("== 1. 建读本并出版勘误新版；展稿引用冻结版次 ==")
        rid, P = build_reader(MA, MB)
        check("两馆叶/装订/读本建立，共 6 页", len(P) == 6, P)
        st, er = MA.post("/api/errata", {
            "reader_id": rid, "base_version": 1,
            "operations": [{"op": "replace",
                            "target": {"page": P[1], "line_start": 1,
                                       "line_end": 1},
                            "lines": ["X 1（勘正）"]}]})
        check("勘误提交成功", st == 200 and er["id"], er)
        st, sign = MA.post(f"/api/errata/{er['id']}/sign", {})
        check("来源馆 A 签认本页勘误", st == 200, sign)
        st, pub = MA.post("/api/errata/publish", {
            "reader_id": rid, "publication_no": "PUB-EXH-1",
            "erratum_ids": [er["id"]]})
        check("勘误出版为读本 v2", st == 200 and pub["version_no"] == 2, pub)
        st, v1 = M.get(f"/api/readers/{rid}/versions/1")
        st2, v2 = M.get(f"/api/readers/{rid}/versions/2")
        check("v1 底本首行仍是原文",
              v1["pages"][0]["lines"][0]["text"] == "X 1",
              v1["pages"][0]["lines"][0])
        check("v2 首行是勘正文",
              v2["pages"][0]["lines"][0]["text"] == "X 1（勘正）",
              v2["pages"][0]["lines"][0])

        wf, wt = long_window()
        st, E1 = M.post("/api/exhibits", {
            "exhibit_id": "E1", "branch_id": "branch_west",
            "branch_name": "西分馆", "booth_id": "B1",
            "booth_name": "一号展位·宋元展",
            "title": "一号展位全本展示",
            "items": [{"reader_id": rid, "version_no": 1,
                       "page_id": P[i]} for i in range(1, 7)]})
        check("馆务发布 E1（6 页有序引用）",
              st == 200 and E1["id"] == "E1" and E1["seq"] == 1
              and [it["ordinal"] for it in E1["items"]] == [1, 2, 3, 4, 5, 6],
              E1)
        check("展稿每页带正文指纹与来源馆",
              all(it["page_hash"] for it in E1["items"])
              and {it["origin_library"] for it in E1["items"]}
              == {"library_A", "library_B"}, E1["items"])
        check("尚未授权时展稿授权汇总为不全",
              E1["authorization"]["all_authorized"] is False,
              E1["authorization"])
        st, badref = M.post("/api/exhibits", {
            "exhibit_id": "E-BAD", "branch_id": "branch_west",
            "booth_id": "B1", "title": "坏引用",
            "items": [{"reader_id": rid, "version_no": 1,
                       "page_id": "page_not_exist"}]})
        check("引用不存在的页被拒",
              st == 409 and badref["error"]["code"] == "page_not_in_edition",
              badref)
        st, dup = M.post("/api/exhibits", {
            "exhibit_id": "E1", "branch_id": "branch_west",
            "booth_id": "B1", "title": "重复编号",
            "items": [{"reader_id": rid, "version_no": 1, "page_id": P[1]}]})
        check("展稿编号不可复用", st == 409
              and dup["error"]["code"] == "exhibit_exists", dup)

        # ================================================================ 2
        print("== 2. 展示授权：来源馆限制 / UTC 窗口 / 重叠 / 撤回权限 ==")
        for i, gid in enumerate(["GA1", "GA2", "GA3", "GA4"], start=1):
            st, g = MA.post("/api/display-grants", {
                "grant_id": gid, "branch_id": "branch_west",
                "reader_id": rid, "version_no": 1, "page_id": P[i],
                "valid_from": wf, "valid_to": wt,
                "reason": "一号展位长期授权"})
            check(f"A 馆为自有页 P{i} 登记授权 {gid}",
                  st == 200 and g["currently_valid"] is True
                  and g["valid_from"] == wf and g["valid_to"] == wt, g)
        st, g5a = MB.post("/api/display-grants", {
            "grant_id": "GB5a", "branch_id": "branch_west",
            "reader_id": rid, "version_no": 1, "page_id": P[5],
            "valid_from": wf, "valid_to": wt})
        st, g5b = MB.post("/api/display-grants", {
            "grant_id": "GB5b", "branch_id": "branch_west",
            "reader_id": rid, "version_no": 1, "page_id": P[5],
            "valid_from": wf, "valid_to": wt, "reason": "续发覆盖"})
        check("同一页可有多条有效授权覆盖",
              st == 200 and g5a["currently_valid"] and g5b["currently_valid"],
              (g5a, g5b))
        sf, st_short = short_window(4)
        st, g6 = MB.post("/api/display-grants", {
            "grant_id": "GB6short", "branch_id": "branch_west",
            "reader_id": rid, "version_no": 1, "page_id": P[6],
            "valid_from": sf, "valid_to": st_short})
        check("P6 短窗口授权登记成功", st == 200 and g6["currently_valid"], g6)
        st, foreign = MA.post("/api/display-grants", {
            "grant_id": "GA-ON-B", "branch_id": "branch_west",
            "reader_id": rid, "version_no": 1, "page_id": P[5],
            "valid_from": wf, "valid_to": wt})
        check("A 馆不能给 B 馆来源页授权",
              st == 409 and foreign["error"]["code"] == "page_other_library",
              foreign)
        st, foreign2 = MB.post("/api/display-grants", {
            "grant_id": "GB-ON-A", "branch_id": "branch_west",
            "reader_id": rid, "version_no": 1, "page_id": P[1],
            "valid_from": wf, "valid_to": wt})
        check("B 馆不能给 A 馆来源页授权",
              st == 409 and foreign2["error"]["code"] == "page_other_library",
              foreign2)
        st, badwin = MA.post("/api/display-grants", {
            "grant_id": "GA-BADWIN", "branch_id": "branch_west",
            "reader_id": rid, "version_no": 1, "page_id": P[2],
            "valid_from": wt, "valid_to": wf})
        check("时间窗起点不早于终点被拒",
              st == 400 and badwin["error"]["code"] == "bad_time_window", badwin)
        st, wrongowner = MB.post("/api/display-grants/GA1/withdraw", {})
        check("非来源馆撤回授权被拒（403）",
              st == 403 and wrongowner["error"]["code"] == "not_grant_owner",
              wrongowner)
        st, elive = M.get("/api/exhibits/E1")
        p5auth = next(p for p in elive["authorization"]["pages"]
                      if p["page_id"] == P[5])
        check("E1 授权汇总显示 P5 被两条授权覆盖",
              set(p5auth["valid_grant_ids"]) == {"GB5a", "GB5b"}, p5auth)
        st, gcount = M.get("/api/display-grants?branch=branch_west")
        check("馆务端共 7 条授权记录", gcount["count"] == 7, gcount["count"])

        # ================================================================ 3
        print("== 3. 分馆首次状态同步；正文通道故障/分次下载/整体启用 ==")
        st, hs = M.get("/api/health")
        central_seq = hs["exhibit_state_seq"]
        st, rs = BR.post("/api/sync/state")
        check("分馆同步状态成功且 seq 对齐馆务",
              st == 200 and rs["applied"] is True
              and rs["state_seq"] == central_seq == 8, rs)
        check("同步快照含 B1/E1 且授权齐全",
              any(b["booth_id"] == "B1" and b["candidate"]
                  and b["candidate"]["authorization_all"]
                  for b in rs["booths"]), rs["booths"])
        st, b1 = BR.get("/api/booths/B1")
        check("正文未齐时展位不可展示，原因 waiting_content",
              st == 200 and b1["displayable"] is False
              and b1["reason"] == "waiting_content", b1)
        proxy.ctrl["content_down"] = True
        st, cs = BR.post("/api/sync/content", {})
        check("正文通道中断时整批下载失败并逐页上报",
              st == 200 and cs["requested"] == 6 and cs["failed"] == 6
              and cs["succeeded"] == 0
              and all(not r["ok"] for r in cs["results"]), cs)
        check("故障代理确实拦截了正文请求", proxy.content_hits >= 6,
              proxy.content_hits)
        st, rs2 = BR.post("/api/sync/state")
        check("同一故障下状态通道仍可同步（通道分离）",
              st == 200 and rs2["applied"] is True
              and rs2["state_seq"] == 8, rs2)
        proxy.ctrl["content_down"] = False
        for i in range(1, 7):
            st, pg = BR.post("/api/sync/page",
                             {"exhibit_id": "E1", "page_id": P[i]})
            check(f"分次下载 E1 第 {i} 页入库",
                  st == 200 and pg["downloaded"] is True
                  and pg["page_hash"] == E1["items"][i - 1]["page_hash"], pg)
            st, ls = BR.get("/api/local/state")
            check(f"第 {i} 页后本地正文数为 {i}",
                  st == 200 and ls["counts"]["pages"] == i,
                  ls["counts"])
            st, bm = BR.get("/api/booths/B1")
            if i < 6:
                check(f"仅 {i}/6 页时不提前启用（不拼半成品）",
                      bm["displayable"] is False
                      and bm["reason"] in ("waiting_content",), bm)
        st, act = BR.post("/api/sync/page",
                          {"exhibit_id": "E1", "page_id": P[1]})
        check("重送同一页幂等（replayed）",
              st == 200 and act["replayed"] is True, act)
        st, b1ok = BR.get("/api/booths/B1")
        check("六页齐全且授权有效后 E1 整体启用并可读取",
              st == 200 and b1ok["displayable"] is True
              and b1ok["exhibit"]["exhibit_id"] == "E1"
              and len(b1ok["exhibit"]["pages"]) == 6, b1ok)
        check("访客拿到的是 v1 底本（勘误未追改展稿）",
              b1ok["exhibit"]["pages"][0]["lines"][0]["text"] == "X 1"
              and b1ok["exhibit"]["pages"][0]["version_no"] == 1
              and b1ok["exhibit"]["pages"][0]["publication_no"] is None,
              b1ok["exhibit"]["pages"][0])
        check("每页带版次与来源馆信息",
              all(p["version_no"] == 1 and p["reader_id"] == rid
                  and p["origin_library"] for p in b1ok["exhibit"]["pages"]),
              b1ok["exhibit"]["pages"])
        check("正文请求含失败 6 + 下载 6 + 重送 1",
              proxy.content_hits >= 13, proxy.content_hits)

        # ================================================================ 4
        print("== 4. 授权到期本地判定隐藏；续发同步后恢复；B2 独立 ==")
        sf2, st2w = short_window(4)
        st, E2 = M.post("/api/exhibits", {
            "exhibit_id": "E2", "branch_id": "branch_west",
            "booth_id": "B2", "booth_name": "二号展位·馆际页",
            "title": "二号展位两页",
            "items": [{"reader_id": rid, "version_no": 1, "page_id": P[5]},
                      {"reader_id": rid, "version_no": 1, "page_id": P[6]}]})
        check("发布 B2/E2（seq=9）", st == 200 and E2["seq"] == 9, E2)
        st, g6s2 = MB.post("/api/display-grants", {
            "grant_id": "GB6short2", "branch_id": "branch_west",
            "reader_id": rid, "version_no": 1, "page_id": P[6],
            "valid_from": sf2, "valid_to": st2w})
        check("为 P6 再发一条 4 秒短授权（seq=10）",
              st == 200 and g6s2["currently_valid"], g6s2)
        BR.post("/api/sync/state")
        st, c2 = BR.post("/api/sync/content", {"booth_id": "B2"})
        check("B2 两页正文下载并启用 E2",
              st == 200 and c2["failed"] == 0 and c2["succeeded"] == 2
              and any(a["exhibit_id"] == "E2" for a in c2["activations"]), c2)
        st, b2 = BR.get("/api/booths/B2")
        check("B2 当前可展示 E2 两页",
              b2["displayable"] is True
              and [p["page_id"] for p in b2["exhibit"]["pages"]] == [P[5], P[6]],
              b2)
        st, b1again = BR.get("/api/booths/B1")
        check("B1 不受 B2 影响仍展示 E1 六页",
              b1again["displayable"] is True
              and b1again["exhibit"]["exhibit_id"] == "E1", b1again)
        print("    …等待短授权到期（约 4.5 秒）…")
        time.sleep(4.5)
        st, b2exp = BR.get("/api/booths/B2")
        check("到期后离线按本地状态+当前时间隐藏 B2",
              st == 200 and b2exp["displayable"] is False
              and b2exp["reason"] == "authorization_expired", b2exp)
        # P6 的授权按「分馆+读本+版次+页」限定，不区分展位：同页的 E1/B1
        # 也会因同一条短授权到期而隐藏，而 P1-P5 的长授权仍有效。
        st, ls4 = BR.get("/api/local/state")
        b1st = next(b for b in ls4["booths"] if b["booth_id"] == "B1")
        b1pages = b1st["active"]["authorization"]["pages"]
        p6row = next(r for r in b1pages if r["page_id"] == P[6])
        p1row = next(r for r in b1pages if r["page_id"] == P[1])
        check("P6 短授权到期同时影响共享该页的 B1；P1-P5 仍有效",
              b1st["displayable"] is False
              and b1st["reason"] == "authorization_expired"
              and p6row["authorized"] is False
              and bool(p6row["expired_grant_ids"])
              and p1row["authorized"] is True,
              {"b1_reason": b1st["reason"], "p6": p6row, "p1": p1row})
        wf2, wt2 = long_window()
        st, g6new = MB.post("/api/display-grants", {
            "grant_id": "GB6new", "branch_id": "branch_west",
            "reader_id": rid, "version_no": 1, "page_id": P[6],
            "valid_from": wf2, "valid_to": wt2, "reason": "续发长期授权"})
        check("馆务续发 P6 长期授权（seq=11）", st == 200 and g6new, g6new)
        st, rs3 = BR.post("/api/sync/state")
        check("分馆同步续发授权", rs3["state_seq"] == 11 and rs3["applied"], rs3)
        st, b2res = BR.get("/api/booths/B2")
        check("续发授权后已启用的 E2 自动恢复展示（正文未重传）",
              b2res["displayable"] is True
              and b2res["exhibit"]["exhibit_id"] == "E2"
              and len(b2res["exhibit"]["pages"]) == 2, b2res)
        st, b1resume6 = BR.get("/api/booths/B1")
        check("P6 续发后共享该页的 B1/E1 同样恢复展示",
              b1resume6["displayable"] is True
              and b1resume6["exhibit"]["exhibit_id"] == "E1",
              b1resume6.get("reason"))

        # ================================================================ 5
        print("== 5. 撤回即时生效（正文通道中断）；恢复授权原稿恢复 ==")
        proxy.ctrl["content_down"] = True
        st, wd = MA.post("/api/display-grants/GA2/withdraw",
                         {"reason": "来源馆临时撤回 P2"})
        check("馆务撤回 GA2（seq=12）",
              st == 200 and wd["withdrawn"] is True, wd)
        st, rs4 = BR.post("/api/sync/state")
        check("状态同步成功（正文通道仍断）",
              st == 200 and rs4["state_seq"] == 12, rs4)
        st, b1wd = BR.get("/api/booths/B1")
        check("同步后 B1 立即因撤回隐藏（无需正文传输）",
              b1wd["displayable"] is False
              and b1wd["reason"] == "authorization_withdrawn", b1wd)
        st, b2ok = BR.get("/api/booths/B2")
        check("撤回只影响 B1 对应页，B2 继续展示",
              b2ok["displayable"] is True, b2ok["reason"])
        st, cempty = BR.post("/api/sync/content", {})
        check("已齐正文不产生下载（通道中断不影响状态判定）",
              cempty["requested"] == 0, cempty)
        st, g2renew = MA.post("/api/display-grants", {
            "grant_id": "GA2renew", "branch_id": "branch_west",
            "reader_id": rid, "version_no": 1, "page_id": P[2],
            "valid_from": wf, "valid_to": wt})
        check("A 馆为 P2 续发新授权（seq=13）", st == 200, g2renew)
        BR.post("/api/sync/state")
        st, b1resume = BR.get("/api/booths/B1")
        check("授权恢复且展位未撤：E1 原稿恢复展示",
              b1resume["displayable"] is True
              and b1resume["exhibit"]["exhibit_id"] == "E1", b1resume)
        proxy.ctrl["content_down"] = False

        # ================================================================ 6
        print("== 6. 撤下展位：旧稿资格终结；撤后新稿整体替换；失权不回退 ==")
        st, td = M.post("/api/branches/branch_west/booths/B1/takedown",
                        {"reason": "展厅装修，撤下一号展位"})
        check("馆务撤下 B1（seq=14）并结束 E1 资格",
              st == 200 and td["takedown_seq"] == 14
              and "E1" in td["ended_exhibit_ids"], td)
        BR.post("/api/sync/state")
        st, b1td = BR.get("/api/booths/B1")
        check("分馆同步后撤下屏障生效：B1 不可展示 booth_taken_down",
              b1td["displayable"] is False
              and b1td["reason"] == "booth_taken_down"
              and b1td["active"]["exhibit_id"] == "E1", b1td)
        st, b2still = BR.get("/api/booths/B2")
        check("撤下 B1 不影响 B2", b2still["displayable"] is True, b2still)
        st, E3 = M.post("/api/exhibits", {
            "exhibit_id": "E3", "branch_id": "branch_west",
            "booth_id": "B1", "title": "装修后重新发布·精选两页",
            "items": [{"reader_id": rid, "version_no": 1, "page_id": P[1]},
                      {"reader_id": rid, "version_no": 1, "page_id": P[2]}]})
        check("撤下后发布 E3（seq=15 > 撤下 seq 14）",
              st == 200 and E3["seq"] == 15, E3)
        BR.post("/api/sync/state")
        st, b1wait = BR.get("/api/booths/B1")
        check("E3 正文未齐前 B1 仍按撤下状态隐藏，不启用 E3",
              b1wait["displayable"] is False
              and b1wait["candidate"]["exhibit_id"] == "E3"
              and b1wait["candidate"]["pages_present"] == 0, b1wait)
        st, c3 = BR.post("/api/sync/content", {"exhibit_id": "E3"})
        check("E3 两页分次下载成功并整体升格替换 E1",
              st == 200 and c3["failed"] == 0 and c3["succeeded"] == 2
              and any(a["exhibit_id"] == "E3"
                      and a["replaced_exhibit_id"] == "E1"
                      for a in c3["activations"]), c3)
        st, b1e3 = BR.get("/api/booths/B1")
        check("B1 现在展示 E3 两页（顺序 P1,P2），不再是 E1 六页",
              b1e3["displayable"] is True
              and b1e3["exhibit"]["exhibit_id"] == "E3"
              and [p["page_id"] for p in b1e3["exhibit"]["pages"]]
              == [P[1], P[2]]
              and b1e3["exhibit"]["pages"][0]["lines"][0]["text"] == "X 1",
              b1e3)
        st, ls6 = BR.get("/api/local/state")
        b1rt = next(b for b in ls6["booths"] if b["booth_id"] == "B1")
        check("本地记录 E3 替换 E1 的激活历史",
              b1rt["active"]["exhibit_id"] == "E3"
              and any(h["exhibit_id"] == "E3"
                      and h["replaced_exhibit_id"] == "E1"
                      for h in b1rt["activation_history"]),
              b1rt.get("activation_history"))
        # 撤回 E3 的 P1 授权（GA1）：E3 失权
        st, _ = MA.post("/api/display-grants/GA1/withdraw",
                        {"reason": "E3 页 P1 授权终止"})
        BR.post("/api/sync/state")
        st, b1lose = BR.get("/api/booths/B1")
        check("E3 失去授权后 B1 隐藏",
              b1lose["displayable"] is False
              and b1lose["reason"] == "authorization_withdrawn", b1lose)
        st, ls7 = BR.get("/api/local/state")
        b1now = next(b for b in ls7["booths"] if b["booth_id"] == "B1")
        check("失权后启用指针仍是 E3，绝不回退 E1",
              b1now["active"]["exhibit_id"] == "E3", b1now)
        st, ga1new = MA.post("/api/display-grants", {
            "grant_id": "GA1new", "branch_id": "branch_west",
            "reader_id": rid, "version_no": 1, "page_id": P[1],
            "valid_from": wf, "valid_to": wt})
        check("P1 新授权续发（seq=17）", st == 200, ga1new)
        BR.post("/api/sync/state")
        st, b1back = BR.get("/api/booths/B1")
        check("E3 恢复授权后继续展示 E3（无回退）",
              b1back["displayable"] is True
              and b1back["exhibit"]["exhibit_id"] == "E3", b1back)
        st, ls8 = BR.get("/api/local/state")
        keys = {p["key"] for p in ls8["pages"]}
        check("正文按键严格隔离：E1/E3 同名页各存一份不混版",
              f"E1\x1f{P[1]}" in keys and f"E3\x1f{P[1]}" in keys
              and f"E3\x1f{P[2]}" in keys, sorted(keys))

        # ================================================================ 7
        print("== 7. 最新稿唯一可新启用；B3 分次/失败/迟到重送；并行同步 ==")
        st, Eold = M.post("/api/exhibits", {
            "exhibit_id": "E-old", "branch_id": "branch_west",
            "booth_id": "B3", "title": "B3 旧稿",
            "items": [{"reader_id": rid, "version_no": 1, "page_id": P[5]}]})
        check("发布 B3 旧稿 E-old（seq=18）", st == 200 and Eold["seq"] == 18, Eold)
        st, Enew = M.post("/api/exhibits", {
            "exhibit_id": "E-new", "branch_id": "branch_west",
            "booth_id": "B3", "title": "B3 最新稿",
            "items": [{"reader_id": rid, "version_no": 1, "page_id": P[6]}]})
        check("发布 B3 最新稿 E-new（seq=19）", st == 200 and Enew["seq"] == 19, Enew)
        BR.post("/api/sync/state")
        st, oldpg = BR.post("/api/sync/page",
                            {"exhibit_id": "E-old", "page_id": P[5]})
        check("仅下载旧稿正文成功", st == 200 and oldpg["ok"], oldpg)
        st, b3 = BR.get("/api/booths/B3")
        check("最新稿 E-new 正文缺失时，已齐全的旧稿也不得新启用",
              b3["displayable"] is False and b3["reason"] == "waiting_content"
              and b3["candidate"]["exhibit_id"] == "E-new", b3)
        st, ls9 = BR.get("/api/local/state")
        b3rt = next(b for b in ls9["booths"] if b["booth_id"] == "B3")
        check("B3 尚无启用稿", b3rt["active"] is None, b3rt)
        proxy.ctrl["content_down"] = True
        st, failpg = BR.post("/api/sync/page",
                             {"exhibit_id": "E-new", "page_id": P[6]})
        check("正文通道故障时单页下载返回 502 且不入库",
              st == 502 and failpg["error"]["code"] in
              ("museum_content_failed", "proxy_content_down",
               "museum_unreachable"), failpg)
        st, ls10 = BR.get("/api/local/state")
        check("失败页没有本地正文键",
              all(p["exhibit_id"] != "E-new" for p in ls10["pages"]), ls10)
        proxy.ctrl["content_down"] = False
        st, newpg = BR.post("/api/sync/page",
                           {"exhibit_id": "E-new", "page_id": P[6]})
        check("通道恢复后 E-new 页下载并整体启用",
              st == 200 and any(a["exhibit_id"] == "E-new"
                                for a in newpg["activations"]), newpg)
        st, b3ok = BR.get("/api/booths/B3")
        check("B3 展示最新稿 E-new 且页文正确",
              b3ok["displayable"] is True
              and b3ok["exhibit"]["exhibit_id"] == "E-new"
              and b3ok["exhibit"]["pages"][0]["lines"][0]["text"] == "X 11",
              b3ok)
        st, rep = BR.post("/api/sync/page",
                          {"exhibit_id": "E-new", "page_id": P[6]})
        check("迟到/重送同页幂等不产生混版",
              st == 200 and rep["replayed"] is True, rep)

        # 并行状态同步（同一 seq 的并发请求）
        results = []

        def concurrent_sync():
            results.append(BR.post("/api/sync/state"))

        threads = [threading.Thread(target=concurrent_sync) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        check("6 个并行状态同步全部 200 且 seq 一致",
              all(s == 200 and r.get("state_seq") == 19
                  for s, r in results), results)

        # ================================================================ 8
        print("== 8. 两端重启持久化；馆务不可达分馆继续服务；失败同步不破坏 ==")
        branch.restart()
        BR = Client(bbase, actor="branch_tester")
        st, lsa = BR.get("/api/local/state")
        check("分馆重启后 state_seq=19 与全部本地数据保留",
              st == 200 and lsa["state_seq"] == 19
              and lsa["counts"]["pages"] == 12
              and lsa["counts"]["booths"] == 3, lsa["counts"])
        for bid, eid in (("B1", "E3"), ("B2", "E2"), ("B3", "E-new")):
            st, bv = BR.get(f"/api/booths/{bid}")
            check(f"重启后 {bid} 仍展示已启用稿 {eid}",
                  bv["displayable"] is True
                  and bv["exhibit"]["exhibit_id"] == eid,
                  {k: bv.get(k) for k in ("displayable", "reason")})
        st, vb = BR.get("/api/verify")
        check("分馆本地哈希链校验通过", vb["ok"] is True and vb["events"] > 0, vb)

        museum.stop()
        st, b1off = BR.get("/api/booths/B1")
        st2, b2off = BR.get("/api/booths/B2")
        st3, b3off = BR.get("/api/booths/B3")
        check("馆务停机后三分馆展位仍按最近状态+时钟离线展示",
              b1off["displayable"] and b2off["displayable"]
              and b3off["displayable"],
              {"B1": b1off.get("reason"), "B2": b2off.get("reason"),
               "B3": b3off.get("reason")})
        st, syncdead = BR.post("/api/sync/state")
        check("馆务不可达时状态同步返回 502",
              st == 502 and syncdead["error"]["code"]
              in ("museum_state_failed", "museum_unreachable",
                  "proxy_upstream_failed"), syncdead)
        st, lsb = BR.get("/api/local/state")
        check("失败同步后本地 seq 与启用稿不变",
              lsb["state_seq"] == 19
              and next(b for b in lsb["booths"] if b["booth_id"] == "B1")
              ["active"]["exhibit_id"] == "E3", lsb["state_seq"])
        mbase = museum.start()
        M = Client(mbase, actor="museum_curator")
        MA = Client(mbase, actor="curator_a", library="library_A")
        st, vmm = M.get("/api/verify")
        check("馆务重启后哈希链仍通过（展陈事件已持久化）",
              vmm["ok"] is True, vmm)
        st, bundle = M.get("/api/exhibit-sync/state?branch=branch_west")
        check("馆务重启后状态快照仍含 3 展稿/11 授权/3 展位",
              st == 200 and len(bundle["exhibits"]) == 5
              and len(bundle["grants"]) == 11
              and bundle["state_seq"] == 19,
              {"ex": len(bundle["exhibits"]), "g": len(bundle["grants"]),
               "seq": bundle["state_seq"]})
        st, rsafter = BR.post("/api/sync/state")
        check("馆务恢复后分馆同步收敛",
              st == 200 and rsafter["state_seq"] == 19, rsafter)

        # ================================================================ 9
        print("== 9. 进程外纯逻辑：乱序快照/时间边界/混版拒绝/重放 ==")
        run_logic_suite(root)

    finally:
        if branch:
            branch.stop()
        if proxy:
            proxy.stop()
        museum.stop()
        shutil.rmtree(root, ignore_errors=True)

    print(f"\n端到端结果：{PASS} 通过, {FAIL} 失败")
    return FAIL


def make_logic_bundle(seq, exhibits, grants, booths):
    return {"service": "museum-exhibit-sync", "state_seq": seq,
            "generated_at": "2026-12-04T12:00:00+00:00",
            "branch_filter": "branch_x",
            "branches": [{"branch_id": "branch_x", "name": "X 分馆",
                          "booths": booths}],
            "exhibits": exhibits, "grants": grants}


def logic_exhibit(eid, seq, booth, items):
    return {"id": eid, "seq": seq, "branch_id": "branch_x", "booth_id": booth,
            "title": eid, "state": "published", "published_at":
            "2026-12-04T11:00:00+00:00", "published_by": "t",
            "created_at": "2026-12-04T11:00:00+00:00", "items": items}


def logic_item(eid, pid, payload, seq_ver=1):
    return {"ordinal": 1, "reader_id": "R1", "reader_title": "逻辑读本",
            "version_no": seq_ver, "doc_id": "D1",
            "publication_no": None, "page_id": pid, "page_label": "p1",
            "origin_library": "LA", "page_hash": bs.hash_page_payload(payload)}


def logic_grant(gid, pid, valid_from, valid_to, withdrawn=False):
    return {"id": gid, "library": "LA", "branch_id": "branch_x",
            "reader_id": "R1", "version_no": 1, "page_id": pid,
            "valid_from": valid_from, "valid_to": valid_to,
            "withdrawn": withdrawn, "withdrawn_at": None,
            "withdrawn_by": None, "withdraw_reason": "", "reason": "",
            "created_at": "2026-12-04T11:00:00+00:00",
            "created_by": "t"}


def logic_page(eid, pid, text="正文"):
    return {"exhibit_id": eid, "page_id": pid, "ordinal": 1,
            "page_label": "p1", "reader_id": "R1",
            "reader_title": "逻辑读本", "version_no": 1, "doc_id": "D1",
            "publication_no": None, "origin_library": "LA",
            "lines": [{"key": "k1", "text": text}]}


def run_logic_suite(root):
    lt = tempfile.mkdtemp(prefix="exhibit_logic_", dir=root)
    T0 = datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)
    long_from = iso_sec(T0 - timedelta(hours=1))
    long_to = iso_sec(T0 + timedelta(hours=24))

    # --- 9.1 seq 防乱序/迟到覆盖 ---------------------------------------
    store = bs.BranchStore(os.path.join(lt, "b1"), "branch_x")
    store.clock = lambda: T0
    p1 = logic_page("Ea", "p1", "甲")
    ea = logic_exhibit("Ea", 1, "X", [logic_item("Ea", "p1", p1)])
    ga = logic_grant("Ga", "p1", long_from, long_to)
    booth = {"booth_id": "X", "name": "X", "status": "active",
             "takedown_seq": 0}
    r3 = store.apply_bundle(make_logic_bundle(3, [ea], [ga], [booth]))
    check("逻辑：seq=3 快照应用", r3["applied"] and store.state["state_seq"] == 3)
    # 唯一（即最新）稿 Ea 正文+授权齐全 -> 启用
    store.ingest_page(p1)
    v = store.booth_view("X")
    check("逻辑：旧稿 Ea 正文+授权齐全后启用",
          v["displayable"] and v["exhibit"]["exhibit_id"] == "Ea", v.get("reason"))
    # 乱序/迟到的旧快照不得覆盖
    old = make_logic_bundle(2, [ea], [ga], [booth])
    ro = store.apply_bundle(old)
    check("逻辑：seq=2 迟到旧快照被拒绝",
          ro["stale"] is True and store.state["state_seq"] == 3, ro)
    # 新稿 Eb 随 seq=4 快照到达；其授权 Gb 窗口 [T0-1h, T0+1h)
    p2 = logic_page("Eb", "p2", "乙")
    eb = logic_exhibit("Eb", 4, "X", [logic_item("Eb", "p2", p2)])
    gb = logic_grant("Gb", "p2", long_from, iso_sec(T0 + timedelta(hours=1)))
    r4 = store.apply_bundle(make_logic_bundle(4, [ea, eb], [ga, gb], [booth]))
    check("逻辑：seq=4 新快照应用且集合替换",
          r4["applied"] and set(store.state["exhibits"]) == {"Ea", "Eb"})
    # Eb 正文未齐：等待期内已启用且仍有资格的 Ea 继续展示
    vwait = store.booth_view("X")
    check("逻辑：新稿正文未齐时旧稿 Ea 继续展示",
          vwait["displayable"] and vwait["exhibit"]["exhibit_id"] == "Ea",
          vwait.get("reason"))

    # --- 9.2 最新稿整体替换；时钟到期隐藏；续发恢复；不回退 -------------
    store.ingest_page(p2)
    v = store.booth_view("X")
    check("逻辑：最新稿 Eb 齐全后整体替换 Ea",
          v["displayable"] and v["exhibit"]["exhibit_id"] == "Eb", v.get("reason"))
    hist = store.state["booths"]["X"]["activation_history"]
    check("逻辑：激活历史记录替换关系",
          hist[-1]["exhibit_id"] == "Eb"
          and hist[-1]["replaced_exhibit_id"] == "Ea", hist)
    store.clock = lambda: T0 + timedelta(hours=2)
    v = store.booth_view("X")
    check("逻辑：授权窗口含起点不含终点；越过终点即隐藏",
          not v["displayable"] and v["reason"] == "authorization_expired",
          v.get("reason"))
    # 边界精确判定：恰在终点时刻无效、恰在起点时刻有效
    g_edge_end = logic_grant("Ge", "p2", iso_sec(T0 - timedelta(hours=1)),
                             iso_sec(T0))
    check("逻辑：now == valid_to 视为过期（不含终点）",
          bs.grant_is_valid(g_edge_end, T0) is False)
    g_edge_start = logic_grant("Gs", "p2", iso_sec(T0),
                               iso_sec(T0 + timedelta(hours=1)))
    check("逻辑：now == valid_from 视为有效（含起点）",
          bs.grant_is_valid(g_edge_start, T0) is True)
    gn = logic_grant("Gb2", "p2", iso_sec(T0 + timedelta(hours=1)),
                     iso_sec(T0 + timedelta(hours=24)))
    # 时钟在 T0+2h：新授权 [T0+1h, T0+24h) 有效
    store.apply_bundle(make_logic_bundle(
        5, [ea, eb], [ga, gb, gn], [booth]))
    v = store.booth_view("X")
    check("逻辑：续发授权后 Eb 恢复展示且不回退 Ea",
          v["displayable"] and v["exhibit"]["exhibit_id"] == "Eb",
          v.get("reason"))

    # --- 9.3 撤下屏障：旧稿资格终结；撤后新稿才可启用 -------------------
    s2 = bs.BranchStore(os.path.join(lt, "b2"), "branch_x")
    s2.clock = lambda: T0
    pre = logic_exhibit("Epre", 5, "Y", [logic_item("Epre", "pa",
                                                     logic_page("Epre", "pa"))])
    gpre = logic_grant("Gpre", "pa", long_from, long_to)
    booth_y = {"booth_id": "Y", "name": "Y", "status": "taken_down",
               "takedown_seq": 10}
    s2.apply_bundle(make_logic_bundle(10, [pre], [gpre], [booth_y]))
    s2.ingest_page(logic_page("Epre", "pa"))
    v = s2.booth_view("Y")
    check("逻辑：撤下屏障后发布的旧稿（seq<=takedown）不得启用",
          s2.state["booths"]["Y"]["active_exhibit_id"] is None
          and v["reason"] == "booth_taken_down", (v.get("reason"),))
    post_payload = logic_page("Epost", "pb", "新稿")
    post = logic_exhibit("Epost", 12, "Y",
                         [logic_item("Epost", "pb", post_payload)])
    gpost = logic_grant("Gpost", "pb", long_from, long_to)
    s2.apply_bundle(make_logic_bundle(11, [pre, post],
                                       [gpre, gpost], [booth_y]))
    s2.ingest_page(post_payload)
    v = s2.booth_view("Y")
    check("逻辑：撤下后发布的新稿（seq>takedown）可整体启用",
          v["displayable"] and v["exhibit"]["exhibit_id"] == "Epost",
          v.get("reason"))

    # --- 9.4 指纹不符 / 跨展稿混页拒绝 ---------------------------------
    s3 = bs.BranchStore(os.path.join(lt, "b3"), "branch_x")
    s3.clock = lambda: T0
    good = logic_page("Eok", "p1", "原文")
    eok = logic_exhibit("Eok", 1, "Z", [logic_item("Eok", "p1", good)])
    gok = logic_grant("Gok", "p1", long_from, long_to)
    s3.apply_bundle(make_logic_bundle(1, [eok], [gok],
                                      [{"booth_id": "Z",
                                        "name": "Z", "status": "active",
                                        "takedown_seq": 0}]))
    tampered = json.loads(json.dumps(good))
    tampered["lines"][0]["text"] = "被篡改"
    try:
        s3.ingest_page(tampered)
        check("逻辑：指纹不符正文拒绝入库", False, "未抛错")
    except bs.ApiError as exc:
        check("逻辑：指纹不符正文拒绝入库",
              exc.status == 409 and exc.code == "page_hash_mismatch",
              exc.code)
    mixed = logic_page("Eok", "p2", "不属于本展稿的页")
    try:
        s3.ingest_page(mixed)
        check("逻辑：引用外页面（混版）拒绝", False, "未抛错")
    except bs.ApiError as exc:
        check("逻辑：引用外页面（混版）拒绝",
              exc.status == 404 and exc.code == "page_not_in_exhibit",
              exc.code)
    check("逻辑：被拒正文未入库",
          all(p.get("page_id") != "p2" for p in s3.state["pages"].values())
          and len(s3.state["pages"]) == 0)

    # --- 9.5 重启重放：启用指针/正文/seq 全部恢复 -----------------------
    reopened = bs.BranchStore(os.path.join(lt, "b1"), "branch_x")
    reopened.clock = lambda: T0 + timedelta(hours=1)
    check("逻辑：重启重放恢复 state_seq=5",
          reopened.state["state_seq"] == 5, reopened.state["state_seq"])
    check("逻辑：重启重放恢复已启用稿 Eb 与正文",
          reopened.state["booths"]["X"]["active_exhibit_id"] == "Eb"
          and bs.page_key("Eb", "p2") in reopened.state["pages"],
          reopened.state["booths"].get("X"))
    v = reopened.booth_view("X")
    check("逻辑：重启后仍可按持久状态读出 Eb 全文",
          v["displayable"] is True
          and v["exhibit"]["pages"][0]["lines"][0]["text"] == "乙",
          v.get("reason"))
    check("逻辑：分支哈希链校验通过", reopened.verify_chain()["ok"] is True)


if __name__ == "__main__":
    rc = main()
    sys.exit(rc if isinstance(rc, int) else (1 if FAIL else 0))
