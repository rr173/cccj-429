#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
数字读本 + 联合勘误出版 端到端自测（真实 HTTP 服务）。
用法： python3 errata_test.py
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

HERE = os.path.dirname(os.path.abspath(__file__))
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

    def post(self, path, body=None):
        body = dict(body or {}, actor=self.actor, library=self.library)
        return self.call("POST", path, body)

    def get(self, path):
        return self.call("GET", path)


def start(port, data):
    proc = subprocess.Popen(
        [sys.executable, "-I", os.path.join(HERE, "server.py"),
         "--port", str(port), "--data", data],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    base = f"http://127.0.0.1:{port}"
    for _ in range(80):
        try:
            urllib.request.urlopen(base + "/api/health", timeout=2)
            return proc, base
        except OSError:
            time.sleep(0.1)
    raise RuntimeError("服务未启动")


def text_of(version_view):
    """把某版读本按页整理成 {ordinal: [行文字]}。"""
    return {p["ordinal"]: [ln["text"] for ln in p["lines"]]
            for p in version_view["pages"]}


def main():
    port = free_port()
    data = tempfile.mkdtemp(prefix="errata_data_")
    proc, base = start(port, data)
    A = Client(base, "curator_a", "library_A")
    B = Client(base, "curator_b", "library_B")
    try:
        # ---------------------------------------------------------------- 1
        print("== 1. 建读本：页序/翻面/照片依据来自装订记录与批准版本 ==")
        a1 = A.post("/api/leaves", {
            "sides": {"recto": {"section": "X", "line_start": 1, "line_end": 2},
                      "verso": {"section": "X", "line_start": 3, "line_end": 4}},
            "photo": {"uri": "file://a1_v1.jpg"}})[1]["id"]
        b1 = B.post("/api/leaves", {
            "sides": {"recto": {"section": "X", "line_start": 5, "line_end": 6},
                      "verso": {"section": "X", "line_start": 7, "line_end": 8}},
            "photo": {"uri": "file://b1_v1.jpg"}})[1]["id"]
        A.post(f"/api/leaves/{a1}/photos", {"uri": "file://a1_v2.jpg"})
        st, prop = A.post("/api/proposals", {"entries": [
            {"leaf_id": a1, "orientation": "normal", "position": 1},
            {"leaf_id": b1, "orientation": "normal", "position": 2}]})
        st, lst = A.post(f"/api/proposals/{prop['id']}/approve", {})
        lid = lst["id"]
        A.post(f"/api/lists/{lid}/handover", {"leaf_ids": [a1, b1]})
        st, lst = A.post(f"/api/lists/{lid}/bind", {"leaf_ids": [a1, b1]})
        entry_ids = [e["entry_id"] for e in lst["versions"][-1]["entries"]]
        check("两叶同批装订", st == 200 and len(lst["bound_parts"]) == 1, st)

        st, lst_now = A.get(f"/api/lists/{lid}")
        brec = lst_now["bound_parts"][0]["entries"][0]
        check("装订记录本身写有翻面次序/区段/行号范围",
              [p["side"] for p in brec["pages"]] == ["recto", "verso"]
              and brec["pages"][0]["line_start"] == 1
              and brec["bound_leaf_revision"] == 1, brec)

        st, reader = A.post("/api/readers", {
            "list_id": lid, "manifest": "MAN-1", "title": "X区段数字读本",
            "entry_ids": entry_ids,
            "pages": [
                {"entry_id": entry_ids[0],
                 "sides": {"recto": ["X 1 起首行", "X 2 次行"],
                           "verso": ["X 3 背首行", "X 4 背次行"]}},
                {"entry_id": entry_ids[1],
                 "sides": {"recto": ["X 5 起首行", ""],
                           "verso": ["X 7 背首行", "X 8 背次行"]}},
            ]})
        rid = reader["id"]
        v1 = reader["versions"][0]
        pages = {p["ordinal"]: p for p in v1["pages"]}
        check("读本按装订记录展开为 4 页", st == 200 and len(pages) == 4,
              len(pages))
        check("页序与翻面次序取自装订朝向",
              [pages[i]["side"] for i in (1, 2, 3, 4)]
              == ["recto", "verso", "recto", "verso"],
              [pages[i]["side"] for i in (1, 2, 3, 4)])
        check("每页保留来源馆", [pages[i]["origin_library"] for i in (1, 2, 3, 4)]
              == ["library_A", "library_A", "library_B", "library_B"])
        check("每页保留装订依据（part/批准版本/叶修订）",
              all(p["basis"]["part_id"] and p["basis"]["version_no"] == 1
                  and p["basis"]["leaf_revision"] == 1 for p in pages.values()))
        check("照片依据为该版批准时锁定的快照（不含后续补拍）",
              all(x["uri"] != "file://a1_v3.jpg"
                  for x in pages[1]["basis"]["photos_locked"])
              and any(x["uri"] == "file://a1_v1.jpg"
                      for x in pages[1]["basis"]["photos_locked"]),
              pages[1]["basis"])
        check("空白行仍保留为页内一行", pages[3]["lines"][1]["text"] == "", pages[3]["lines"])
        pids = {p["ordinal"]: p["page_id"] for p in v1["pages"]}
        doc1 = v1["doc_id"]

        # 空白面：整面可提交为空（页仍保留，行数按装订记录）
        st, blank_reader = A.post("/api/readers", {
            "list_id": lid, "entry_ids": [entry_ids[1]],
            "pages": [{"entry_id": entry_ids[1],
                       "sides": {"recto": ["X 5 起首行", ""],
                                 "verso": ["", ""]}}]})
        check("空白面仍按装订记录成页（可整面空白）",
              st == 200 and len(blank_reader["versions"][0]["pages"]) == 2
              and [ln["text"] for ln in
                   blank_reader["versions"][0]["pages"][1]["lines"]] == ["", ""],
              blank_reader)

        # ---------------------------------------------------------------- 2
        print("== 2. 读本建立后，实物更正/照片更新/清单关闭不追改 ==")
        A.post(f"/api/leaves/{a1}/correct", {
            "sides": {"recto": {"section": "X", "line_start": 40, "line_end": 41},
                      "verso": {"section": "X", "line_start": 42, "line_end": 43}}})
        A.post(f"/api/leaves/{a1}/photos", {"uri": "file://a1_v3.jpg"})
        A.post(f"/api/lists/{lid}/close", {})
        st, rv = A.get(f"/api/readers/{rid}/versions/1")
        check("关闭清单后读本 v1 正文与依据仍原样",
              rv["doc_id"] == doc1 and text_of(rv)[1] ==
              ["X 1 起首行", "X 2 次行"] and len(rv["pages"]) == 4)

        # ---------------------------------------------------------------- 3
        print("== 3. 提交勘误：整行替换/删除/插入 + 校证引文；冲突拒绝 ==")
        st, e1 = A.post("/api/errata", {
            "reader_id": rid, "base_version": 1,
            "operations": [
                {"op": "replace", "target": {"page": pids[2],
                                             "line_start": 1, "line_end": 1},
                 "lines": ["X 3 背首行（勘正）"]},
            ],
            "citations": [{"page": pids[3], "line_start": 1, "line_end": 2,
                           "note": "校证：B馆起首两行"}]})
        e1id = e1["id"]
        check("勘误提交成功且内容固定（含内容哈希）",
              st == 200 and e1["content_hash"], e1)
        check("受影响页的来源馆为签认方（A、B 两馆）",
              e1["required_libraries"] == ["library_A", "library_B"],
              e1["required_libraries"])
        check("新勘误待签认", e1["state"] == "pending"
              and e1["missing_signatures"] == ["library_A", "library_B"], e1)
        st, bad = A.post("/api/errata", {
            "reader_id": rid, "base_version": 1,
            "operations": [
                {"op": "replace", "target": {"page": pids[1], "line_start": 1,
                                             "line_end": 2}, "lines": ["a"]},
                {"op": "delete", "target": {"page": pids[1], "line_start": 2,
                                            "line_end": 2}}]})
        check("同勘误内重叠替换被拒",
              st == 409 and bad["error"]["code"] == "erratum_conflict", bad)
        st, bad2 = A.post("/api/errata", {
            "reader_id": rid, "base_version": 1,
            "operations": [
                {"op": "insert", "page": pids[4], "before_line": 2, "lines": ["i"]},
                {"op": "insert", "page": pids[4], "after_line": 1, "lines": ["j"]}]})
        check("同一插入点被争用两次被拒",
              st == 409 and any(c["reason"] == "duplicate_insert_slot"
                                for c in bad2["error"]["details"]["conflicts"]), bad2)

        # ---------------------------------------------------------------- 4
        print("== 4. 签认：按来源馆分别签，可查操作人与审阅底稿 ==")
        st, s1 = A.post(f"/api/errata/{e1id}/sign", {"library": "library_A"})
        st, s2 = B.post(f"/api/errata/{e1id}/sign", {"library": "library_B"})
        check("两馆签齐", st == 200 and s2["state"] == "signed"
              and s2["missing_signatures"] == [], s2)
        sigs = s2["signatures"]
        check("签认可查到操作人、所属馆与当时底稿",
              {x["library"] for x in sigs} == {"library_A", "library_B"}
              and all(x["actor"] for x in sigs)
              and all(x["base_version"] == 1 and x["base_doc_id"] == doc1
                      for x in sigs), sigs)
        st, dup = A.post(f"/api/errata/{e1id}/sign", {"library": "library_A"})
        check("同一馆重复签认被拒",
              st == 409 and dup["error"]["code"] == "already_signed", dup)

        # ---------------------------------------------------------------- 5
        print("== 5. 出版：整批纳入同一新版本；幂等与单号复用 ==")
        st, pub1 = A.post("/api/errata/publish", {
            "reader_id": rid, "publication_no": "PUB-1", "erratum_ids": [e1id]})
        check("出版成功生成新版本", st == 200 and pub1["version_no"] == 2, pub1)
        st, rv2 = A.get(f"/api/readers/{rid}/versions/2")
        check("新版正文已应用替换",
              text_of(rv2)[2][0] == "X 3 背首行（勘正）", text_of(rv2)[2])
        check("同版可读到页依据与所纳入勘误及签认",
              rv2["pages"][1]["origin_library"] == "library_A"
              and rv2["pages"][1]["basis"]["version_no"] == 1
              and rv2["errata"][0]["id"] == e1id
              and len(rv2["errata"][0]["signatures"]) == 2)
        # 已含已出版勘误的单号若再混入新勘误，属于换组 -> 拒绝
        st, same = A.post("/api/errata/publish", {
            "reader_id": rid, "publication_no": "PUB-1",
            "erratum_ids": [e1id]})
        check("同单号同组重送返回原版号",
              st == 200 and same["version_no"] == 2
              and same.get("idempotent_replay"), same)
        # 换一组：先造一份可签齐的新勘误
        st, e2 = B.post("/api/errata", {
            "reader_id": rid, "base_version": 2,
            "operations": [{"op": "insert", "page": pids[4], "before_line": 1,
                            "lines": ["X 7 前加注行"]}]})
        e2id = e2["id"]
        B.post(f"/api/errata/{e2id}/sign", {"library": "library_B"})
        st, reuse = A.post("/api/errata/publish", {
            "reader_id": rid, "publication_no": "PUB-1",
            "erratum_ids": [e2id]})
        check("复用单号换一组被拒",
              st == 409 and reuse["error"]["code"] == "publication_no_reused",
              reuse)

        # ---------------------------------------------------------------- 6
        print("== 6. 行号平移不改原行：旧签认仍可用 ==")
        st, e3 = B.post("/api/errata", {
            "reader_id": rid, "base_version": 2,
            "operations": [{"op": "insert", "page": pids[4], "before_line": 1,
                            "lines": ["X 7 页首加行"]}]})
        e3id = e3["id"]
        B.post(f"/api/errata/{e3id}/sign", {"library": "library_B"})
        st, pub2 = A.post("/api/errata/publish", {
            "reader_id": rid, "publication_no": "PUB-2",
            "erratum_ids": [e3id]})
        check("页首插入出版为 v3", st == 200 and pub2["version_no"] == 3, pub2)
        st, e2now = B.get(f"/api/errata/{e2id}")
        check("页首插入使同点另一勘误失效（插入点被占用）",
              e2now["applicable_now"] is False
              and any(x["reason"] == "insert_slot_occupied"
                      for x in e2now["invalid_ranges"]), e2now["invalid_ranges"])
        check("失效范围可回查并给出重提提示，原签认保留",
              e2now["invalid_ranges"][0]["page"] == pids[4]
              and e2now.get("relocation_hints")
              and len(e2now["signatures"]) == 1
              and e2now["signatures"][0]["base_version"] == 2, e2now)

        # 另一份目标靠后、行号因页首插入平移的勘误，签认后仍可出版
        st, e4 = B.post("/api/errata", {
            "reader_id": rid, "base_version": 3,
            "operations": [{"op": "replace", "target": {"page": pids[4],
                                                         "line_start": 2,
                                                         "line_end": 2},
                            "lines": ["X 8 背次行（勘正）"]}]})
        e4id = e4["id"]
        B.post(f"/api/errata/{e4id}/sign", {"library": "library_B"})
        # 再插入一页首行，造成行号平移（不触及第 2 行原文）
        st, e5 = B.post("/api/errata", {
            "reader_id": rid, "base_version": 3,
            "operations": [{"op": "insert", "page": pids[4], "before_line": 1,
                            "lines": ["X 7 再前置行"]}]})
        e5id = e5["id"]
        B.post(f"/api/errata/{e5id}/sign", {"library": "library_B"})
        st, pub3 = A.post("/api/errata/publish", {
            "reader_id": rid, "publication_no": "PUB-3", "erratum_ids": [e5id]})
        check("平移版本出版为 v4", st == 200 and pub3["version_no"] == 4, pub3)
        st, e4now = B.get(f"/api/errata/{e4id}")
        check("行号平移后原签认仍适用",
              e4now["applicable_now"] is True and e4now["state"] == "signed", e4now)
        st, pub4 = A.post(f"/api/errata/publish", {
            "reader_id": rid, "publication_no": "PUB-4", "erratum_ids": [e4id]})
        check("沿用原签认出版成功", st == 200 and pub4["version_no"] == 5, pub4)
        st, rv5 = A.get(f"/api/readers/{rid}/versions/5")
        check("v5 同版文本与纳入勘误一致",
              "X 8 背次行（勘正）" in text_of(rv5)[4]
              and e4id in [e["id"] for e in rv5["errata"]], text_of(rv5)[4])

        # ---------------------------------------------------------------- 7
        print("== 7. 原行被改写或删除后再补回相同文字：依赖者失效 ==")
        st, e6 = A.post("/api/errata", {
            "reader_id": rid, "base_version": 5,
            "operations": [{"op": "replace", "target": {"page": pids[1],
                                                         "line_start": 1,
                                                         "line_end": 1},
                            "lines": ["X 1 起首行（改）"]}]})
        e6id = e6["id"]
        A.post(f"/api/errata/{e6id}/sign", {"library": "library_A"})
        st, dep = B.post("/api/errata", {
            "reader_id": rid, "base_version": 5,
            "operations": [{"op": "delete", "target": {"page": pids[1],
                                                        "line_start": 1,
                                                        "line_end": 1}}]})
        # dep 也删第1行，与 e6 若同批会争用同一行；单独签认后先不出版
        B.post(f"/api/errata/{dep['id']}/sign", {"library": "library_A"})
        B.post(f"/api/errata/{dep['id']}/sign", {"library": "library_B"})
        st, pub5 = A.post("/api/errata/publish", {
            "reader_id": rid, "publication_no": "PUB-5", "erratum_ids": [e6id]})
        check("改写原行出版为 v6", st == 200 and pub5["version_no"] == 6, pub5)
        st, back = A.post("/api/errata", {
            "reader_id": rid, "base_version": 6,
            "operations": [{"op": "replace", "target": {"page": pids[1],
                                                         "line_start": 1,
                                                         "line_end": 1},
                            "lines": ["X 1 起首行"]}]})
        A.post(f"/api/errata/{back['id']}/sign", {"library": "library_A"})
        st, pub6 = A.post("/api/errata/publish", {
            "reader_id": rid, "publication_no": "PUB-6",
            "erratum_ids": [back["id"]]})
        check("补回相同文字出版为 v7", st == 200 and pub6["version_no"] == 7, pub6)
        st, depnow = B.get(f"/api/errata/{dep['id']}")
        check("即便文字相同，原行被改写后依赖者仍失效",
              depnow["applicable_now"] is False
              and depnow["state"] == "invalid", depnow["invalid_ranges"])
        st, dep_pub = B.post("/api/errata/publish", {
            "reader_id": rid, "publication_no": "PUB-7",
            "erratum_ids": [dep["id"]]})
        check("失效勘误整批拒发",
              st == 409 and dep_pub["error"]["code"] == "publication_rejected", dep_pub)

        # ---------------------------------------------------------------- 8
        print("== 8. 引用中间被插入新行 -> 依赖引用的勘误失效 ==")
        st, cite = B.post("/api/errata", {
            "reader_id": rid, "base_version": 7,
            "operations": [{"op": "replace", "target": {"page": pids[3],
                                                         "line_start": 1,
                                                         "line_end": 1},
                            "lines": ["X 5 起首行（勘正）"]}],
            "citations": [{"page": pids[3], "line_start": 1, "line_end": 2},
                          {"page": pids[2], "line_start": 1, "line_end": 1}]})
        citeid = cite["id"]
        B.post(f"/api/errata/{citeid}/sign", {"library": "library_B"})
        A.post(f"/api/errata/{citeid}/sign", {"library": "library_A"})
        st, mid = B.post("/api/errata", {
            "reader_id": rid, "base_version": 7,
            "operations": [{"op": "insert", "page": pids[3], "before_line": 2,
                            "lines": ["X 5/6 之间夹行"]}]})
        midid = mid["id"]
        B.post(f"/api/errata/{midid}/sign", {"library": "library_B"})
        A.post(f"/api/errata/{midid}/sign", {"library": "library_A"})
        st, pub8 = A.post("/api/errata/publish", {
            "reader_id": rid, "publication_no": "PUB-8", "erratum_ids": [midid]})
        check("引文中段插入出版为 v8", st == 200 and pub8["version_no"] == 8, pub8)
        st, cite_now = B.get(f"/api/errata/{citeid}")
        check("引用范围不再连续，勘误失效",
              cite_now["applicable_now"] is False
              and any(x["reason"] == "citation_not_contiguous"
                      for x in cite_now["invalid_ranges"]), cite_now["invalid_ranges"])
        check("失效勘误保留原签认供回查",
              len(cite_now["signatures"]) == 2
              and cite_now["signatures"][0]["base_version"] == 7, cite_now["signatures"])

        # ---------------------------------------------------------------- 9
        print("== 9. 同批：一份破坏另一份位置/校证 -> 整批不能出版 ==")
        st, x = B.post("/api/errata", {
            "reader_id": rid, "base_version": 8,
            "operations": [{"op": "replace", "target": {"page": pids[2],
                                                         "line_start": 1,
                                                         "line_end": 1},
                            "lines": ["X 3 背首行（另改）"]}]})
        st, y = B.post("/api/errata", {
            "reader_id": rid, "base_version": 8,
            "operations": [{"op": "insert", "page": pids[2], "before_line": 2,
                            "lines": ["X 3/4 之间夹行"]}]})
        B.post(f"/api/errata/{x['id']}/sign", {"library": "library_A"})
        B.post(f"/api/errata/{y['id']}/sign", {"library": "library_A"})
        check("两份各自内容合法（争用同点在不同勘误内）",
              x.get("id") and y.get("id"))
        st, batch_bad = A.post("/api/errata/publish", {
            "reader_id": rid, "publication_no": "PUB-9",
            "erratum_ids": [x["id"], y["id"]]})
        check("同批相互破坏整批拒绝",
              st == 409 and batch_bad["error"]["code"] == "publication_rejected"
              and any(p["reason"] in ("target_broken_by_batch", "interference")
                      for p in batch_bad["error"]["details"]["problems"]),
              batch_bad)
        st, ybad = A.post("/api/errata/publish", {
            "reader_id": rid, "publication_no": "PUB-9b",
            "erratum_ids": [x["id"], y["id"]]})
        check("整批失败不产生任何版本（读本仍为 v8）",
              A.get(f"/api/readers/{rid}")[1]["current_version"] == 8)

        # ---------------------------------------------------------------- 10
        print("== 10. 未签齐的勘误不能进入出版批 ==")
        st, un = B.post("/api/errata", {
            "reader_id": rid, "base_version": 8,
            "operations": [{"op": "delete", "target": {"page": pids[2],
                                                        "line_start": 2,
                                                        "line_end": 2}}]})
        B.post(f"/api/errata/{un['id']}/sign", {"library": "library_B"})
        st, notsigned = A.post("/api/errata/publish", {
            "reader_id": rid, "publication_no": "PUB-10",
            "erratum_ids": [un["id"]]})
        check("未签齐时整批拒绝并指出缺签馆",
              st == 409 and any(p["reason"] == "not_fully_signed"
                                and p["missing_libraries"] == ["library_A"]
                                for p in notsigned["error"]["details"]["problems"]),
              notsigned)

        # ---------------------------------------------------------------- 11
        print("== 11. 并发签认/出版：先后可解释、读取同版 ==")
        st, ce = B.post("/api/errata", {
            "reader_id": rid, "base_version": 8,
            "operations": [{"op": "replace", "target": {"page": pids[2],
                                                         "line_start": 2,
                                                         "line_end": 2},
                            "lines": ["X 4 背次行（并发勘正）"]}],
            "citations": [{"page": pids[3], "line_start": 1, "line_end": 1}]})
        results = []

        def race(client):
            results.append(client.call("POST", f"/api/errata/{ce['id']}/sign",
                                       {"actor": client.actor,
                                        "library": "library_A"}))
        t1 = threading.Thread(target=race, args=(A,))
        t2 = threading.Thread(target=race, args=(A,))
        t1.start(); t2.start(); t1.join(); t2.join()
        codes = sorted(r[0] for r in results)
        check("并发签认同馆：一成一拒，签认不重复",
              codes == [200, 409] and any(
                  r[1]["error"]["code"] == "already_signed"
                  for r in results if r[0] == 409), results)
        B.post(f"/api/errata/{ce['id']}/sign", {"library": "library_B"})
        check("另一来源馆补签后签齐",
              B.get(f"/api/errata/{ce['id']}")[1]["state"] == "signed")

        out = []

        def pub_race():
            out.append(A.post("/api/errata/publish", {
                "reader_id": rid, "publication_no": "PUB-11",
                "erratum_ids": [ce["id"]]}))
        ta = threading.Thread(target=pub_race)
        tb = threading.Thread(target=pub_race)
        ta.start(); tb.start(); ta.join(); tb.join()
        vnos = sorted(r[1].get("version_no") for r in out if r[0] == 200)
        check("并发同单号同组出版：得到同一版本号",
              all(r[0] == 200 for r in out) and vnos == [9, 9], out)
        st, rv9 = A.get(f"/api/readers/{rid}/versions/9")
        check("读者一次读到同版正文/依据/勘误",
              ce["id"] in [e["id"] for e in rv9["errata"]]
              and text_of(rv9)[2][1] == "X 4 背次行（并发勘正）"
              and all(p["basis"] for p in rv9["pages"]), text_of(rv9)[2])

        # ---------------------------------------------------------------- 11b
        print("== 11b. 一份勘误跨多页：替换+删除+插入，同一版全部生效 ==")
        st, multi = A.post("/api/errata", {
            "reader_id": rid, "base_version": 9,
            "operations": [
                {"op": "replace", "target": {"page": pids[1],
                                             "line_start": 2, "line_end": 2},
                 "lines": ["X 2 次行（勘正）"]},
                {"op": "delete", "target": {"page": pids[3],
                                            "line_start": 2, "line_end": 2}},
                {"op": "insert", "page": pids[4], "before_line": 1,
                 "lines": ["X 7 更前一行"]},
            ]})
        mid = multi["id"]
        check("跨页勘误受影响页含三页来源馆",
              st == 200 and multi["affected_pages"] == sorted(
                  [pids[1], pids[3], pids[4]])
              and multi["required_libraries"] == ["library_A", "library_B"], multi)
        A.post(f"/api/errata/{mid}/sign", {"library": "library_A"})
        B.post(f"/api/errata/{mid}/sign", {"library": "library_B"})
        st, pubm = A.post("/api/errata/publish", {
            "reader_id": rid, "publication_no": "PUB-12",
            "erratum_ids": [mid]})
        check("跨页勘误出版为 v10", st == 200 and pubm["version_no"] == 10, pubm)
        st, rv10 = A.get(f"/api/readers/{rid}/versions/10")
        check("三页修改同版生效",
              "X 2 次行（勘正）" in text_of(rv10)[1]
              and "X 5/6 之间夹行" not in text_of(rv10)[3]
              and text_of(rv10)[4][0] == "X 7 更前一行", text_of(rv10))

        # ---------------------------------------------------------------- 12
        print("== 12. 重启后仍可查任一出版版及其勘误与签认 ==")
        st, health_before = A.get("/api/health")
        proc.terminate(); proc.wait(timeout=10)
        proc, base = start(free_port(), data)
        A = Client(base, "curator_a", "library_A")
        B = Client(base, "curator_b", "library_B")
        st, rv9b = A.get(f"/api/readers/{rid}/versions/9")
        check("重启后出版版正文与依据仍在",
              st == 200 and text_of(rv9b)[2][1] == "X 4 背次行（并发勘正）")
        st, e1b = A.get(f"/api/errata/{e1id}")
        check("重启后勘误签认与出版信息仍在",
              len(e1b["signatures"]) == 2 and e1b["publication_no"] == "PUB-1"
              and e1b["state"] == "published", (e1b.get("signatures"),
                                                e1b.get("publication_no"),
                                                e1b.get("state")))
        st, rr = A.get(f"/api/readers/{rid}")
        check("重启后读本全部版本仍可查",
              len(rr["versions"]) == 10 and rr["current_version"] == 10,
              (len(rr["versions"]), rr["current_version"]))
        st, ver = A.get("/api/verify")
        check("哈希链仍校验通过", ver["ok"] is True, ver)
        st, ev = A.get("/api/events?type=errata_published&slim=1")
        check("出版事件可按类型回查", ev["count"] >= 6, ev["count"])
    finally:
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
