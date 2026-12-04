# 散叶合订修复服务（本地 Python JSON HTTP 服务）

仅依赖 Python 3.10+ 标准库，无需安装任何第三方包。两个馆的用户可同时对同一服务
登记、纠正、交接实物叶片并开立/批准送修清单，所有写操作在全局锁内串行化，
读取到的实物去向与可装判定始终一致。

服务由三端组成：

| 进程 | 文件 | 职责 |
|---|---|---|
| 馆务端 | `server.py` | 现有全部领域（叶片/提案/清单/读本/勘误）+ 复制许可、订单、送印登记、撤回 + **数字展陈：展稿发布、分时展示授权、撤展位、同步供给** |
| 印务端 | `print_service.py` | 独立持久化的模拟印务：排队、整批开印、整批停印；不连接真实打印机，可单独重启 |
| 分馆展陈端 | `branch_service.py` | 每个分馆一个、独立持久化、可单独重启的本地 HTTP 服务：分别同步馆务状态与正文、离线按最近状态+当前时间判定、原子启用展稿、向分馆访客提供展位全文 |

## 启动

```bash
# 1) 印务端（独立进程、独立数据目录，可单独重启）
python3 print_service.py --port 8001 --data ./print_data

# 2) 馆务端（用 --print-url 指向印务端；留空则印务不可达模式）
python3 server.py --port 8000 --data ./data --print-url http://127.0.0.1:8001

# 3) 分馆展陈端（--branch-id 绑定本分馆；--museum-url 指向馆务端）
python3 branch_service.py --port 8002 --data ./branch_west_data \
    --branch-id branch_west --museum-url http://127.0.0.1:8000

# 健康检查
curl -s http://127.0.0.1:8000/api/health
curl -s http://127.0.0.1:8001/api/health
curl -s http://127.0.0.1:8002/api/health
# 分馆自带极简展厅控制台（浏览器打开）
#   http://127.0.0.1:8002/
# 历史哈希链校验（三端各自独立）
curl -s http://127.0.0.1:8000/api/verify
curl -s http://127.0.0.1:8001/api/verify
curl -s http://127.0.0.1:8002/api/verify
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

### 复制许可、订单与送印
- `POST /api/licenses` 来源馆登记复制许可
  ```json
  {"actor":"curator_a","library":"library_A",
   "license_id":"L-1","reader_id":"reader_xxx","version_no":1,
   "purpose":"馆际复制-研究用","total_units":4,
   "pages":["page_a","page_b"]}
  ```
  - 只能登记**本馆来源**的页面（`origin_library == library`），且须属于
    指定出版版；`total_units` 为总页次上限，**一页印三份消耗三个页次**；
    许可可跨页共用这一总量。
- `GET /api/licenses?reader=…&library=…` / `GET /api/licenses/{id}`
  含 `used_units`（已开印扣额）、`held_units`（在途占额）、
  `free_units`、`reserved_units`（为订单余量保留）、
  `uncommitted_units`、`withdrawal_state` 与用到它的 `batches[]`。
- `POST /api/licenses/{id}/withdraw` 来源馆撤回：`{"actor":"curator_a",
  "library":"library_A","reason":"…"}`，只有来源馆可撤。
  - 受理后立即停止用该许可登记**新批次**；相关已送出批次交印务端按
    「开印与停印谁先成立」定论：先开印的保留原扣额与逐页归属，先停印的整批
    不得开印、页次退回订单待印。
  - 印务端不可达时状态为 `processing`（仍占额），恢复后 `reconcile` 收敛。
- `POST /api/orders` 开订单：读本 + 版号 + 用途 + 各页正整数份数
  ```json
  {"actor":"curator_a","order_id":"O-1","reader_id":"reader_xxx",
   "version_no":1,"purpose":"馆际复制-研究用",
   "pages":[{"page_id":"page_a","copies":4},{"page_id":"page_b","copies":4}]}
  ```
  - 订单底本在建单时固定：之后读本出版新版本不改变既有订单的 `version_no`，
    新版本许可也不参与旧订单的配额。
- `GET /api/orders` / `GET /api/orders/{id}`：`page_state[]` 逐页给出
  `requested/printed/in_flight/pending`；`reservations[]` 为当前保留的逐页
  许可搭配；`waitlisted` 表示整笔余量候补；`batches[]` 含每批进度。
- `POST /api/orders/{id}/batches` 送印：`batch_no` 由调用者指定
  ```json
  {"actor":"curator_a","batch_no":"B-1",
   "items":[{"page_id":"page_a","license_id":"L-1","copies":2},
            {"page_id":"page_b","license_id":"L-2","copies":1}]}
  ```
  - 只能从该订单**已保留余量**中取页次，超出即 409
    `batch_exceeds_reservation`；许可须与订单的读本/版号/用途一致。
  - 同号同请求重送返回原批次及进度（`idempotent_replay`），不重复占额；
    同号改内容 409 `batch_no_reused`；已停印的编号重送恒为 `cancelled`。
- `GET /api/print/batches?order=…&state=…` / `GET /api/print/batches/{no}`
  馆务端批次台账：`state`（`pending` 未送达 / `queued` / `printed` /
  `cancelled` / `rejected`）、`licenses[]` 逐许可归属、`progress`。
- `POST /api/print/batches/{no}/stop` 馆员停印排队批次；开印后停印不生效。
- `POST /api/print/reconcile` 与印务端核对/补送所有未决批次（恢复通信后用）。
- `GET /api/copy-accounting` 同一时点读取订单余量、许可占额与已印扣额，
  `consistent` 表明各部分互相对得上。

印务端（独立 HTTP，调用方直接指定批次编号，无需 `actor`）：

| 端点 | 作用 |
|---|---|
| `POST /api/batches` | 排队；同号同内容幂等返回原批次，同号异内容 409 |
| `GET /api/batches` / `GET /api/batches/{no}` | 队列与单批进度 |
| `POST /api/batches/{no}/start` | 整批开印，永久扣额；已停印的批次 409 |
| `POST /api/batches/{no}/cancel` | 整批停印；已开印 409；**批次不存在时留下停印墓碑**，之后同号送印不会排队 |
| `GET /api/verify` / `GET /api/events` / `GET /api/health` | 历史校验与观测 |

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

## 复制订单与送印：规则与实现对应

| 规则 | 实现 |
|---|---|
| 许可由页面来源馆登记，限定读本出版版、该馆若干页、用途与总页次 | `create_license` 校验 `origin_library`、版内页、`total_units` 正整数 |
| 同页印三份消耗三个页次；许可可跨页共用总量 | 配额按「许可总量→页」二部图分配，`copies` 直接计页次 |
| 订单选定读本、版号、用途与各页正整数份数 | `create_order`；`seq` 记接收先后 |
| 多份许可可覆盖同一页，订单可合用不同许可 | 流网络允许多许可汇入同一页；批次逐页记 `license_id` |
| 按接收先后判定：能配齐才为订单保留配额，配不齐整笔余量候补 | `plan_allocations` 逐单将前缀需求入流，最大流饱和才保留 |
| 确定一单能否配齐时允许调整较早订单未送印的许可搭配 | 每轮对已保留前缀整体重算流，搭配可变但保留页次不减 |
| 新许可、撤回、停印返还都重新判定候补 | 所有视图即时调用 `_plan_now()`，无缓存配额 |
| 新出版版本不改既有订单底本，也不继承旧版许可 | 订单存 `version_no`；`_planning_licenses` 按版号/用途过滤 |
| 馆员从已保留余量分批送印，编号由调用者指定 | `register_print_batch`；`_check_batch_reservation` 超额即拒 |
| 已登记的页次、版号、许可归属固定 | 批次存 `content_hash`、`items`、`version_no`；重送校验 |
| 同号同请求返回原批次及进度，改动拒绝，不重复占额 | 编号幂等 + `batch_no_reused` 409 |
| 独立持久化、可单独重启的本地印务服务 | `print_service.py`，自有 `events.log` + `state.json` |
| 排队批次可停印；开印视为实物已出、永久扣额 | 印务端 `cancel`/`start`；馆务端按 `printed`/`cancelled` 记扣额 |
| 已送印页次在开印/停印确认前占额，结果不明也不得挪用 | `_order_state` 把 `pending/queued` 记为 `in_flight` |
| 恢复通信后必须能查实开印或停印结果 | `POST /api/print/reconcile` 查询/补送并按印务端状态归档 |
| 撤回受理后停止用该许可登记新批次 | `license_withdrawing` 409；撤回许可不入 `_planning_licenses` |
| 已送出批次以印务端开印/停印谁先成立为准 | 印务端终态不可逆；馆务端 `_apply_print_state` 不覆盖已确认历史 |
| 先停印的整批不得开印，页次退回待印，有效配额可重分配 | 印务端停印后 `start` 409；订单 `pending` 回升，`_plan_now` 重判 |
| 停印先到、原送印请求晚到或重送也不能重新排队 | 印务端墓碑批次：同号 `submit` 恒返回 `cancelled` |
| 印务不可达时可显示撤回处理中，恢复后收敛 | `withdrawal.state=processing`；`_finalize_withdrawal` 待无未决批次才生效 |
| 同一时点查询订单余量/占额/已印必须对得上 | `GET /api/copy-accounting` 全部由批次推导并给出 `consistent` |
| 两端分别重启或重送不改变已确认历史 | 两端各自哈希链重放；`printed/cancelled` 为终态 |

## 数字展陈与离线分馆服务（断网继续展示古籍读本）

在既有馆务服务上新增「展稿发布 + 分时展示授权 + 同步供给」域，并新增独立的
**分馆展陈端 `branch_service.py`**：每个分馆一个进程、一个数据目录，可随时
独立重启；馆务断连后，分馆按最近一次成功同步的馆务状态与当前 UTC 时间继续
判定和展示。全程仅用标准库，沿用现有本地 JSON HTTP + `actor`/`library`
的可信馆内调用方式（默认绑 `127.0.0.1`，与印务端一致，无第三方依赖）。

### 核心概念与不变量

- **展稿 exhibit**：馆务为「某分馆 `branch_id` + 某展位 `booth_id`」发布，
  含标题与一组**按展示顺序**排列的引用 `items[]`，每项是
  `{reader_id, version_no, page_id}`。发布时逐页冻结版次引用与正文指纹
  `page_hash`；引用的是当时的出版版页面（版本正文已随读本/勘误冻结），
  **后来出版的勘误新版本不改变已发布展稿的底本**。
- **展示授权 display_grant**：由页面的**来源馆**（页面 `origin_library`）
  登记，五重限定 `branch_id / reader_id / version_no / page_id` 与一段
  UTC 时间窗 `[valid_from, valid_to)`（**含起点、不含终点**）；可提前撤回；
  同一页可有多条授权相互覆盖，展示时取并集，每页至少一条当前有效授权才可展。
- **撤下展位**：`POST .../takedown` 推进该展位的单调撤下序号
  `takedown_seq`（与展稿 `seq` 同一条展陈域事件计数）。撤下同时结束该展位
  **此前所有展稿**的展示资格；之后重新发布的展稿只有 `seq > takedown_seq`
  才具备启用资格。
- **两条独立同步通道**：
  - 状态通道 `GET /api/exhibit-sync/state?branch=…`：展稿元数据、授权
    （含撤回标记与时间窗）、展位撤下屏障的完整快照，带全局单调 `state_seq`；
  - 正文通道 `GET /api/exhibit-sync/content/<exhibit_id>/<page_id>`：
    单页完整页文与版次，可分次下载、可失败重试、可重送，按
    `(展稿, 页)` 严格键隔离并校验指纹。
- **分馆启用状态机（每个展位独立）**：
  - 只有分馆已同步的**最新发布稿**可以新启用；旧稿即使正文齐全也不能越级启用；
  - 最新稿必须**正文齐全（指纹一致）且每页当前有有效授权、且未被撤下屏障
    拦住**，才作为**一个整体**原子取代本地已启用稿；半成品绝不展示、不拼版；
  - 等待期间，已启用稿若仍有资格（展位未撤、每页授权当前有效）就继续展示，
    否则隐藏；授权恢复（续发授权同步到位）且展位未撤时，已启用原稿自动恢复；
  - 新稿一旦启用，旧稿立即永久退役；新稿之后失去授权只隐藏本展位，
    **绝不回退**被它替换的旧稿；
  - 访客读取与离线判定只用本地最近确认状态 + 当前时钟，不发起任何馆务调用。
- **乱序/并行/迟到与重启**：状态快照按 `state_seq` 防覆盖（旧快照拒绝）；
  馆务状态同步成功后，撤回/续发/撤展位立即进入本地判定，与正文传输是否
  中断无关；分馆全部本地变更写 append-only 哈希链 `events.log` +
  `state.json` 快照，重启重放后继续遵守已收到的变更与已启用展稿；迟到的
  旧状态/旧正文不能恢复已撤展项，也不能拼出混版正文。

### 馆务端新增端点（`server.py`）

写操作仍需 `actor`；授权与撤回还需 `library`（或由 `actor.library` 提供）。

| 端点 | 作用 |
|---|---|
| `POST /api/branches` | 登记/更新分馆 `{branch_id, name}`（发布展稿时也会自动建档） |
| `GET /api/branches` / `GET /api/branches/{branch}` | 分馆与各展位视图（含 `latest_exhibit_id`、`post_takedown_exhibit_ids`） |
| `POST /api/branches/{branch}/booths/{booth}/takedown` | 撤下展位：`{actor, reason}`，返回 `takedown_seq` 与 `ended_exhibit_ids` |
| `POST /api/exhibits` | 发布展稿：`{exhibit_id?, branch_id, branch_name?, booth_id, booth_name?, title, items:[{reader_id, version_no, page_id}]}`；校验页属于该出版版；返回含逐页授权汇总 `authorization` |
| `GET /api/exhibits` / `GET /api/exhibits/{id}` | 展稿列表（可 `?branch=&booth=`）/详情（含每页授权覆盖） |
| `POST /api/display-grants` | 来源馆登记分时授权：`{grant_id?, library, branch_id, reader_id, version_no, page_id, valid_from, valid_to, reason?}`；非本馆来源页 `409 page_other_library`，窗口非法 `400 bad_time_window` |
| `GET /api/display-grants` / `GET /api/display-grants/{id}` | 授权查询（可 `?branch=&library=&reader=&withdrawn=`），视图含 `currently_valid` |
| `POST /api/display-grants/{id}/withdraw` | 来源馆提前撤回（他馆 `403 not_grant_owner`；重复撤回幂等） |
| `GET /api/exhibit-sync/state?branch=branch_west` | **状态同步通道**：`{state_seq, branches[], exhibits[], grants[]}` 完整快照 |
| `GET /api/exhibit-sync/content/{exhibit_id}/{page_id}` | **正文下载通道**：单页 `lines[]` + 版次 + `page_hash` |

馆务侧 curl 示例（`reader_xxx`/`page_a` 来自上文「数字读本」流程）：

```bash
# 发布某分馆某展位的新展稿（items 顺序即展示顺序；版次引用冻结）
curl -s -X POST http://127.0.0.1:8000/api/exhibits \
  -H 'Content-Type: application/json' \
  -d '{"actor":"museum_curator","exhibit_id":"E-W1-001",
       "branch_id":"branch_west","branch_name":"西分馆",
       "booth_id":"B1","booth_name":"一号展位",
       "title":"宋元读本展厅首展",
       "items":[{"reader_id":"reader_xxx","version_no":1,"page_id":"page_a"},
                {"reader_id":"reader_xxx","version_no":1,"page_id":"page_b"}]}'

# 来源馆 A 给本馆 page_a 登记一段 UTC 授权（含起点、不含终点）
curl -s -X POST http://127.0.0.1:8000/api/display-grants \
  -H 'Content-Type: application/json' \
  -d '{"actor":"curator_a","library":"library_A","grant_id":"G-A-pa-1",
       "branch_id":"branch_west","reader_id":"reader_xxx","version_no":1,
       "page_id":"page_a","valid_from":"2026-12-04T00:00:00+00:00",
       "valid_to":"2026-12-31T00:00:00+00:00"}'

# 提前撤回 / 撤下展位（下次分馆状态同步即生效，不必重传正文）
curl -s -X POST http://127.0.0.1:8000/api/display-grants/G-A-pa-1/withdraw \
  -H 'Content-Type: application/json' -d '{"actor":"curator_a","library":"library_A"}'
curl -s -X POST http://127.0.0.1:8000/api/branches/branch_west/booths/B1/takedown \
  -H 'Content-Type: application/json' -d '{"actor":"museum_curator","reason":"展厅装修"}'

# 两条同步通道（也可由分馆服务代为调用）
curl -s 'http://127.0.0.1:8000/api/exhibit-sync/state?branch=branch_west'
curl -s  http://127.0.0.1:8000/api/exhibit-sync/content/E-W1-001/page_a
```

### 分馆端端点（`branch_service.py`）

| 端点 | 作用 |
|---|---|
| `GET /` | 极简中文展厅控制台（浏览器打开，列出各展位并可逐位读取全文） |
| `GET /api/health` | 分馆进程健康、绑定分馆、本地 `state_seq` 与计数 |
| `GET /api/booths` | 全部分展位状态摘要（轻量，不含正文） |
| `GET /api/booths/{booth}` | **访客读取一个展位**：可展示时返回 `displayable:true` 与 `exhibit.pages[]`（全部页文 `lines` + 每页读本标题/版次/文档号/出版单号/来源馆）；不可展示返回 `displayable:false` + `reason` |
| `GET /api/booths/{booth}/status` | 单展位状态/候选稿进度/逐页授权，不含正文 |
| `POST /api/sync/state` | 从馆务状态通道拉取快照并按 `state_seq` 应用；返回各展位判定与本次激活记录；馆务不可达 `502 museum_unreachable` 且本地状态不变 |
| `POST /api/sync/page` | 下载单页正文 `{exhibit_id, page_id}`，校验指纹入库并尝试整体启用；重送返回 `replayed:true` |
| `POST /api/sync/content` | 下载缺失正文：`{}` 默认覆盖各展位最新稿+已启用稿的缺页；可带 `{"exhibit_id":…}` 或 `{"booth_id":…}`；逐页上报成功/失败，失败不影响其他页 |
| `POST /api/sync/run` | 便捷组合：先状态后正文（两通道在内部仍独立） |
| `GET /api/local/state` | 运维视图：`state_seq`、展稿/授权/展位/正文计数、各展位状态与激活历史、本地正文键与指纹 |
| `GET /api/verify` / `GET /api/events` | 分馆哈希链校验与本地事件 |

不可展示原因码：`booth_taken_down`（展位已撤且本稿发布于撤下之前）、
`authorization_withdrawn` / `authorization_expired` /
`authorization_not_yet_valid` / `authorization_missing`（逐页授权判定）、
`waiting_content`（最新稿正文未齐）、`content_incomplete`（已启用稿正文
缺失/指纹异常，正常不会发生）、`no_enabled_exhibit`。

分馆操作示例：

```bash
# 1) 同步馆务发布与授权状态（撤回/续发/撤展位此刻进入本地判定）
curl -s -X POST http://127.0.0.1:8002/api/sync/state \
  -H 'Content-Type: application/json' -d '{}'

# 2) 分次下载正文（可重复；网络失败后重调即可，已齐页不重复下载）
curl -s -X POST http://127.0.0.1:8002/api/sync/content \
  -H 'Content-Type: application/json' -d '{}'
curl -s -X POST http://127.0.0.1:8002/api/sync/page \
  -H 'Content-Type: application/json' \
  -d '{"exhibit_id":"E-W1-001","page_id":"page_a"}'

# 3) 访客一次读取一个展位（断网也可用；到期/撤回/撤展则得到不可展示原因）
curl -s http://127.0.0.1:8002/api/booths/B1 | python3 -m json.tool

# 4) 运维观察与重启后核对
curl -s http://127.0.0.1:8002/api/local/state | python3 -m json.tool
curl -s http://127.0.0.1:8002/api/verify
# 重启（Ctrl-C 后同命令再启动，数据目录不变）：
#   python3 branch_service.py --port 8002 --data ./branch_west_data \
#       --branch-id branch_west --museum-url http://127.0.0.1:8000
```

分馆数据目录下：`events.log` 为本地哈希链（`branch_state_synced` /
`branch_page_stored` / `branch_exhibit_activated` 三类事件），`state.json`
为快照；启动始终以日志重放为准。分馆进程本身不持有任何后台轮询：同步由
上述端点（或定时任务/cron 调 `POST /api/sync/state` 与
`POST /api/sync/content`）触发；访客读取纯本地判定，因此馆务长时间停机
不影响已启用且授权仍在时间窗内的展位继续展示。

### 数字展陈：规则与实现对应

| 规则 | 实现 |
|---|---|
| 馆务发布某分馆某展位新展稿，指定标题与按序排列的读本/出版版/页 | `Store.publish_exhibit`；`items[].ordinal` 即展示顺序；逐页 `_version_pages` 校验版次与页 |
| 访客一次读一个展位，拿到同一展稿全部页文与版次，或得知不可展示 | 分馆 `GET /api/booths/{id}`：可展示返回同一 `active` 展稿全部页与每页版次；否则 `displayable:false` + 原因码 |
| 后来出版的勘误不改变已发布展稿底本 | 展稿固化 `(reader_id, version_no, page_id)` 与 `page_hash`；读本新版本只追加，旧版页面不变；自测断言 v1 原文不被 v2 勘正追改 |
| 来源馆只能给自己提供的页授权 | `create_display_grant` 比对页 `origin_library` 与授权馆，不符 `409 page_other_library`；撤回同样校验属主 |
| 授权限定分馆/读本/版次/页/UTC 时间窗（含起不含止），可提前撤回，多授权覆盖同页 | grant 五字段 + `parse_utc`/`grant_is_valid`（`start <= now < end`）；撤回置位并出事件；`exhibit_grant_status` 逐页取有效授权并集 |
| 展稿每页展示时都须有有效授权 | 启用闸门 `_exhibit_readiness_locked` 与读取判定 `booth_status_locked` 都逐页核对；任一页失权整位隐藏，不提供残缺展稿 |
| 离线按最近确认状态与当前时间判定，到期停止 | 访客路径不访问馆务；`BranchStore.clock` 取 UTC；时间窗在本地重算，短窗实测到期隐藏，边界用例验证 `now==end` 无效、`now==start` 有效 |
| 状态同步成功后立即反映撤回/续发/撤展位，正文中断也一样 | 状态通道是独立小快照；`apply_bundle` 全量替换元数据并保留本地启用指针；撤回/撤下后 `GET booths` 即刻变化（自测用故障代理只断正文通道验证） |
| 撤下展位结束此前所有展稿资格；撤后只能启用撤后发布稿 | 单调 `takedown_seq` 屏障：启用与展示都要求 `exhibit.seq > takedown_seq`；撤下事件返回 `ended_exhibit_ids`；逻辑与 E2E 双覆盖 |
| 可分次下载各页；失败/迟到/重送 | `POST /api/sync/page` 单页；故障代理制造 503/502；入库指纹校验；同键重送 `replayed:true` 幂等；失败页不入库、不阻塞其他页 |
| 最新稿正文齐全且全页授权才整体取代已启用稿 | `_reevaluate_booth_locked`：最新稿 ready 才一次性切换 `active_exhibit_id` 并写激活事件；缺页/失权期间不动指针 |
| 等待期旧稿有资格继续展示，否则隐藏；授权恢复原稿恢复 | 切换前 `active` 保留；读取侧动态判定；续发授权同步后无需重传正文即恢复（E2E 覆盖撤回恢复与到期续发恢复） |
| 新版启用后失权不回退旧稿 | 切换即把旧稿移入 `activation_history` 退役；失权时指针仍是新稿；自测显式断言无回退 |
| 只有已同步最新发布稿可新启用 | 候选恒为 `max(seq)`；旧稿即使先下载齐全也不激活（B3 场景与逻辑套件覆盖） |
| 各展位独立，未受影响展位继续内容 | 状态机按 `booth_id` 独立字典；B1 撤回/撤下时 B2、B3 全程可展示 |
| 分别同步状态与下载正文的途径 | 馆务两个只读通道 + 分馆 `/api/sync/state` 与 `/api/sync/content`、`/api/sync/page` |
| 同步并行/乱序返回安全 | 快照 `state_seq` 单调；`apply_bundle` 拒绝 `seq < local`；6 并发同步与乱序包逻辑测试 |
| 重启遵守已收变更与已启用稿；迟到数据不恢复撤展项/不拼混版 | 分馆哈希链+快照重放；正文键 `exhibit_id\x1fpage_id` 且哈希校验；引用外页 `404 page_not_in_exhibit`；分馆/馆务分别重启 E2E |
| 沿用可信馆内调用方式 | 纯标准库、环回 HTTP、JSON、`actor`/`library` 约定，与 `print_service.py`/`PrintClient` 同风格；无新依赖 |

## 测试

```bash
python3 smoke_test.py         # 原有合订修复：15 组场景、52 项断言
python3 errata_test.py        # 数字读本 + 联合勘误出版：13 组场景、53 项断言
python3 copy_orders_test.py    # 复制订单 + 送印/撤回/开印交错：11 组场景、57 项断言
python3 exhibit_test.py       # 数字展陈 + 离线分馆：9 组场景、124 项断言（真实进程+故障代理+纯逻辑）
```

`exhibit_test.py` 起**馆务端与分馆端真实进程**，并在两者之间加入可切换
的故障代理（可只断正文通道、统计正文请求），覆盖：两馆建读本与勘误新版
不改展稿底本；展稿发布校验；来源馆授权限制、UTC 窗口边界、多授权重叠、
撤回权限；状态/正文两通道分离与正文故障/分次/重送/指纹；首次同步后六页
齐全才整体启用；短授权真实到期隐藏与续发恢复；撤回在正文中断时即时生效
与恢复；撤下屏障终结旧稿、撤后新稿 E3 整体替换 E1、E3 失权不回退；
B3「旧稿齐全也不能越级启用最新稿」与正文失败/迟到重送；6 个并行状态同步；
分馆重启（12 个正文键/3 展位/激活指针保留）、馆务停机离线展示、失败同步
不破坏状态、馆务重启哈希链；以及进程外状态机套件（乱序快照拒绝、时间
边界、指纹不符/混版拒绝、事件重放恢复）。

`copy_orders_test.py` 起**两端真实进程**，覆盖：许可登记与来源馆限制、
先到先得保留与整笔候补、新许可到达后调整较早订单搭配、从保留余量送印与
幂等重送/改单拒绝/超额拒绝、印务端开印后永久扣额与晚到停印无效、
撤回即时停印并退回页次、撤回后不得再用该许可、开印先于撤回保留逐页归属、
印务不可达时占额与撤回处理中、恢复后收敛、停印迁移先到与迟到送印不重排队、
两端分别重启后已确认历史不变、新出版版本不改订单底本且不继承旧版许可。
