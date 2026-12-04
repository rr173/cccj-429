# 散叶合订修复服务（本地 Python JSON HTTP 服务）

仅依赖 Python 3.10+ 标准库，无需安装任何第三方包。两个馆的用户可同时对同一服务
登记、纠正、交接实物叶片并开立/批准送修清单，所有写操作在全局锁内串行化，
读取到的实物去向与可装判定始终一致。

## 启动

```bash
python3 server.py --port 8000 --data ./data
# 健康检查
curl -s http://127.0.0.1:8000/api/health
# 历史哈希链校验
curl -s http://127.0.0.1:8000/api/verify
```

数据目录下：

| 文件 | 作用 |
|---|---|
| `events.log` | append-only 哈希链事件日志，每条事件含 `prev_hash`/`event_hash`（SHA-256，规范 JSON 序列化） |
| `state.json` | 加速启动的状态快照；日志存在时始终以日志重放为准 |

`GET /api/verify` 重算整条哈希链；篡改、删除、重排任意一条事件都会被发现。

## 领域规则与实现对应

| 规则 | 实现 |
|---|---|
| 叶片有正反面、各侧抄本区段与行号范围，照片可更新且留痕 | `leaf.sides.recto/verso`、`leaf.photos[]` 只追加，纠正历史在 `revision_history` |
| 提案指定排列、朝向、页位；缺叶位断开连续性 | `proposal.entries(position/orientation/page_position)`、`proposal.gaps`；连续性分析把落在两个条目页位之间的缺叶位视为段间断点 |
| 相邻页仅在同一区段且行号恰好相接（`end+1 = next start`）才连续 | `pages_adjacent()`；`analysis.breaks` 给出每个断点的人类可读原因 |
| 每张实物同时只能进入一份已批准清单 | 批准预检 `_validate_for_approval`：`locked_by_other_list` 直接 409 |
| 失效/被另案锁定的叶可被草案引用，不能进入批准单 | 草案不拦截；批准时按 `leaf_invalid` / `locked_by_other_list` 拒绝并返回明细，`GET /api/proposals/{id}` 的 `approval_precheck` 可预先查看 |
| 批准时同时锁住可调出实物与对应照片证据 | 批准生成版本快照 `version.evidence`：叶 revision + 当时全部照片深拷贝；事后更新照片不影响已锁证据 |
| 馆方纠正正反标记或两侧行号 | `POST /api/leaves/{id}/correct`，`flip=true` 交换正反，或提交 `sides` 重写 |
| 未装订单必须按新证据重新判定 | 纠正/失效自动触发 `_reevaluate_lists_after_leaf_change`，清单转 `re_review`，交接冻结 |
| 倒向能恢复连续时只提示可修正，须修复组确认后重新批准 | 求解器 `solve_correctable` 给出每条目的建议朝向；未带 `confirm=true` 的批准返回 409；`confirm-correction` 显式确认后生成新版本 |
| 已装部分不得逆转/重新调拨，保留当时证据 | 新版本中已装订条目的叶/页位/朝向任何变更或移除均 409；已装叶不可退回；关闭清单不释放已装叶 |
| 未装部分须能对接纠正后的边界 | 装订接口对当前证据做连续性校验，`binding_not_continuous` 时拒绝 |
| 已装部分之间出现新内部矛盾 | 清单转 `conflicted`：只能保留已装事实并 `close` 关闭未装部分，不能再批准/装订/重排 |
| 部分交接，剩余叶须新版批准后才能继续移交 | 版本门控 `last_handover_version`；已退回叶在新版本下可再次移交 |
| 已交未装叶只能继续装订或明确退回后才能被别案调走 | 退回 `return` 才解锁；关闭前若有未决已交叶返回 `unresolved_handed_leaves` |
| 可核对的历史依据 | 哈希链事件日志 + 每批准版本的证据快照 + 叶修订历史，全部可重放、可校验 |

## 端点一览

写操作请求体均需带 `actor`（操作人），可选 `library`。

### 实物叶片
- `POST /api/leaves` 登记
  ```json
  {"actor":"curator_a","library":"library_A","location":"A柜1",
   "sides":{"recto":{"section":"X","line_start":1,"line_end":2},
            "verso":{"section":"X","line_start":3,"line_end":4}},
   "photo":{"uri":"file://a1_v1.jpg"}}
  ```
- `GET /api/leaves` / `GET /api/leaves/{id}`（含全部提案/清单引用与当前去向）
- `POST /api/leaves/{id}/photos` 更新照片（只追加）
- `POST /api/leaves/{id}/correct` 纠正：`{"flip": true}` 或 `{"sides": {...}}`，响应含受影响清单的重判结果
- `POST /api/leaves/{id}/invalidate` 标记失效

### 提案
- `POST /api/proposals` 创建草案（`entries[]` + 可选 `gaps[]`）
- `GET /api/proposals/{id}` 含连续性分析 `analysis` 与批准预检 `approval_precheck`
- `POST /api/proposals/{id}/update` 修改草案
- `POST /api/proposals/{id}/approve` 批准；对 `re_review` 清单须 `"confirm": true`

### 送修清单
- `GET /api/lists` / `GET /api/lists/{id}`（含 `live_analysis` 与 `bindability`：已装/在途/待交/退回、已装间是否冲突）
- `POST /api/lists/{id}/revise` 改提案（已装条目强制原样保留），生成新草案
- `POST /api/lists/{id}/confirm-correction` 修复组确认「可修正」建议并重新批准
- `POST /api/lists/{id}/handover` 部分交接 `{"leaf_ids":[...]}`
- `POST /api/lists/{id}/bind` 装订一批已交接叶（按当前证据校验连续性）
- `POST /api/lists/{id}/return` 明确退回已交未装叶并解锁
- `POST /api/lists/{id}/close` 关闭；冲突清单只保留已装事实

### 数字读本
- `POST /api/readers` 建读本：清单号 + 选中的已装条目 + 每面逐行转录
  ```json
  {"actor":"editor","library":"library_A",
   "list_id":"list_xxx", "manifest":"MAN-1", "title":"X区段数字读本",
   "entry_ids":["entry_a","entry_b"],
   "pages":[
     {"entry_id":"entry_a","sides":{"recto":["X 1 起首行","X 2 次行"],
                                    "verso":["X 3 背首行","X 4 背次行"]}},
     {"entry_id":"entry_b","sides":{"recto":["X 5 起首行", ""],
                                    "verso":["X 7 背首行","X 8 背次行"]}}]}
  ```
  - `entry_ids` 省略时取该清单全部已装条目；顺序以装订记录为准。
  - `pages` 与选中条目一一对应（按条目顺序）。每项给 `sides`，或给一个
    顺序 `lines` 列表，由服务按装订记录的换面/行数切分；允许空白行、空白面。
  - 页序/翻面次序/行号范围取该条目实际装订记录与绑定时的批准版本叶修订；
    每页冻结 `origin_library` 与 `basis`（清单、批准版本号、装订 part、
    条目、叶修订、批准时锁定的照片快照）。之后实物更正、照片更新、清单
    关闭都不追改已开读本。
- `GET /api/readers` / `GET /api/readers/{id}`（含全部版本、勘误清单与当前版）
- `GET /api/readers/{id}/versions/{no}` 逐页查阅某一版：
  `pages[]`（`ordinal`、`page_label`、`entry_id`、`side`、`origin_library`、
  `basis`、`lines[{key,text}]`）与同版 `errata[]`（含操作、引文、签认）。

### 联合勘误
- `POST /api/errata` 提交勘误（底稿为某个已出版版）
  ```json
  {"actor":"editor","library":"library_A",
   "reader_id":"reader_xxx", "base_version":3,
   "operations":[
     {"op":"replace","target":{"page":"page_xxx","line_start":1,"line_end":1},
      "lines":["X 3 背首行（勘正）"]},
     {"op":"delete","target":{"page":"page_yyy","line_start":2,"line_end":2}},
     {"op":"insert","page":"page_yyy","before_line":2,"lines":["新行"]}],
   "citations":[{"page":"page_zzz","line_start":1,"line_end":2,"note":"校证"}]}
  ```
  - 位置一律用「底稿页 `page` + 页内行号（1 起）」；插入用行间位置
    `before_line`（该行之前）或 `after_line`（该行之后），页首/页尾即边界，
    空白页用 `before_line=1`。
  - 同一勘误内替换/删除范围重叠，或两次争用同一插入点，返回 409
    `erratum_conflict`。
  - 提交即固化：操作被解析成稳定行键 + 插入点签名，附 `content_hash`、
    受影响页及来源馆 `required_libraries`。
- `GET /api/errata?reader=reader_xxx&state=pending` / `GET /api/errata/{id}`
  含 `applicable_now`、`invalid_ranges`（失效的页与行范围/插入点）、
  `relocation_hints`（按现行版行号给出的重提提示）、`missing_signatures`。
- `POST /api/errata/{id}/sign` 签认：`{"actor":"curator_a","library":"library_A"}`
  - 仅受影响页的来源馆可签；签认前检查现行适用性。
  - 签认记录操作人、所属馆、底稿 `base_version`/`base_doc_id` 与审阅页。
  - 其他改动只造成行号平移时，原签认继续可用；原行被改写/删除后补回相同
    文字、引文中段被插入、插入点被占用，则勘误失效，签认原样保留供回查。
- `POST /api/errata/publish` 按发布单号整批出版
  ```json
  {"actor":"editor","reader_id":"reader_xxx",
   "publication_no":"PUB-1","erratum_ids":["err_a","err_b"]}
  ```
  - 只收已签齐、尚未出版且当前仍适用的勘误；只要一份失效、未签齐，或
    一份会破坏同批另一份的修改位置/校证，整批 409 `publication_rejected`，
    不产生新版本。
  - 一起出版的勘误全部落入同一个新版本；返回 `version_no`（读本版本）
    与 `version_node`（出版前读本版本）。
  - 同单号同组重送返回原 `version_no`（`idempotent_replay: true`）；
    同单号换一组返回 409 `publication_no_reused`。

### 历史
- `GET /api/events?type=errata_published&slim=1`
- `GET /api/verify`

## 数字读本与联合勘误：规则与实现对应

| 规则 | 实现 |
|---|---|
| 建读本用清单号、选中已装条目、每面逐行转录，可有空白面 | `POST /api/readers`；`create_reader` 校验条目确为该清单已装条目，空白行/空白面保留为空行 |
| 页序、翻面次序、照片依据取自实际装订记录与对应批准版本 | 条目装订时固化 `entry.pages`（side/区段/行号范围）；`_entry_page_basis` 取 `evidence_version_no` 对应批准版本的叶修订与 `photos_locked` |
| 读本页面保留来源馆与装订依据 | 每页 `origin_library` + `basis`（清单/批准版本/part/叶修订/照片快照） |
| 后来的实物更正、照片更新、清单关闭不追改已开读本 | 页面与依据在建读本时深拷贝进版本；读本只追加新版本 |
| 勘误以已出版版为底稿，可含一页或多页的替换/删除/插入与校证引文 | `submit_erratum` 的 `base_version` + `operations` + `citations` |
| 位置以底稿页与页内行号表达，插入用行间位置 | `target.page/line_start/line_end`；`before_line`/`after_line`；页首/页尾为界限 |
| 同勘误内重叠替换/争用同一插入点应拒绝 | `check_operations_conflict`（409 `erratum_conflict`） |
| 提交后勘误内容固定 | 提交即写入 `resolved_operations`、`deps`、`content_hash`，之后只读 |
| 由被修改/引用页的来源馆各自签认，可查操作人与当时底稿 | `required_libraries` 由受影响页来源馆求并；签认记录 actor/library/base_version/base_doc_id |
| 目标范围与引文原行须仍为原行且连续 | 稳定行键 `line.key`；`check_live_targets` 按行键核对存在性与相邻性 |
| 插入处两侧原来的行须仍相邻；页首/页尾作为界限 | 插入点签名 `between|left|right`、`head|right`、`tail|left`；任一相邻性破坏即失效 |
| 其他改动仅造成行号变化时仍可使用原签认 | 定位全部按行键而非行号，平移不改键 |
| 原行改写/删除后补回相同文字、引文中段插入、插入点被占用则失效 | 替换/删除生成新键，旧键消失；即使文字相同也不复用旧键 |
| 失效应指出范围并保留原签认供回查 | `applicable_now=false` + `invalid_ranges` + `relocation_hints`，`signatures` 不动 |
| 签认与出版都检查当前适用性 | `sign_erratum` 与 `publish_errata` 都调用 `_erratum_applicability` |
| 一批中一份失效或破坏另一份则整批不出版 | `publish_errata` 汇总 problems（含 `_batch_interference`），有任一问题 409 |
| 可一起出版的必须全部纳入同一新版本 | 逐份按提交先后落到现行版，生成单个 `reader.versions[]` 新版本 |
| 并发出版/签认有可解释先后顺序；阅读同版 | 全部写操作在 `Store.lock` 内串行；读某版返回该版正文/依据/勘误 |
| 重启后仍可查任一版本及其勘误签认 | 读本、勘误写入哈希链事件快照并重放 |
| 同单号同组重送返回原版号；换组拒绝 | `reader.publications[pub_no]` 记 `group_hash`/`version_no` |

## 测试

```bash
python3 smoke_test.py      # 原有合订修复：15 组场景、52 项断言
python3 errata_test.py     # 数字读本 + 联合勘误出版：13 组场景、53 项断言
```

`errata_test.py` 覆盖：建读本时的页序/翻面/来源馆/装订与照片依据冻结、
空白面成页、建本后更正与关闭不追改、勘误内重叠与争用插入点拒绝、
两馆分签与重复签拒绝、整批出版与版本同版读取、同单号幂等与换组拒绝、
行号平移仍沿用原签认、改写后补回相同文字仍失效、引文中段插入致失效、
同批相互破坏整批拒绝、未签齐拒发、跨多页替换/删除/插入同版生效、
并发签认与并发同单号出版、重启后版本/勘误/签认可查与哈希链校验。
