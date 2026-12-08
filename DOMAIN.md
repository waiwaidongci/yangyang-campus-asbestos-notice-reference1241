# 校园公众停用告示索引

松岚学院服务台接收总务组的公开告示。来访者可能提到北园旧教学楼或连廊房间号。总务组更新告示时会使用新楼名，需要沿着房区的固定标识找到当前有效版本。

按校区、楼名别称、带门牌的区域线索和到访小时检索公开关停告示。回执包含置信度、告示编号、时间区间和原文，仅用于服务台查找公开通知。

## 在线操作

| 操作 | 用途 |
| --- | --- |
| `open-evidence-shelf`、`advance-evidence-clock` | 登记证据架并按当前值推进业务时钟 |
| `stage-campus-public-notices` | 固化草案及脏数据隔离结果，重复提交同样内容可重放 |
| `publish-campus-notice-edition` | 校验草案依赖的代数，再原子调整当前资料版次 |
| `register-audience`、`revoke-audience` | 按预期纪元更新读取角色、可引用范围与交付渠道 |
| `locate-closure-notice` | 按 `words`、`campus`、`building_hint`、`zone_hint`、`visit_hour` 检索当前证据；有效期内返回原文，期满/撤下只给区间与原因 |
| `inspect-notice-original` | 期满或撤下后按文档/公告编号核对不可变原文 |
| `cleanup-campus-public-notices` | 按作业键幂等清理期满/撤下告示，记录处置与回执；重试不新增处置、不改回执 |
| `read-notice-disposition`、`list-notice-dispositions` | 清理处置与作业结果的索引回读 |
| `open-campus-notice-file`、`refine-evidence-question` | 保存首次问题，并按当前回合号提交追问 |
| `prepare-evidence-copy`、`issue-evidence-copy`、`read-evidence-copy` | 基于可交付回合生成摘要，签发前重新校对证明；副本冻结原版原文并可回读 |

资料架中的版次以已发布指针为准，同一草案保留当时的底稿与逐条验收结果。更正草案只替换或撤下指定来源，正常材料随版次继承。标题、原文和结构化条件进带权倒排，候选按业务匹配度、词项分值和来源编号排序。公开引文返回文档版本和读者的引用指印。任何新发布或权限纪元变化都会使旧版证明失效。

## 期满、撤下与清理

- 同一稳定楼区标识 `(building, zone_id)` 的现行依据只取**已发布**版次中最高公告编号的 lineage head；草案从不参与。
- 查询到访小时落在公告窗口 `[start, end)` 内才返回 `closure_notice_found` 并附原文引文；落在结束端点及之后返回 `notice_expired`（`reason=window_expired`），答复位只给 `window` 区间、`last_valid_at=end`（最后有效时刻边界）与原因，不再携带过期原文引文。
- 最高编号的最新告示被后续版次 `remove` 撤下时，查询返回 `notice_withdrawn`（`reason=source_withdrawn`），给出其区间、最后有效时刻、来源文档与撤下版次；旧继承告示即使自身窗口仍开放，也不得重当现行依据。
- 过期或撤下的原文仍保留在不可变的 `document_revisions` 与历史版次中，可用 `inspect-notice-original`（及 `read-notice-original` 等别名）按文档或公告编号核对；权限范围照常校验。
- 已签发副本在签发时把当时的 `decision` 与逐字引文冻结进 `evidence_copy_snapshots`，`read-evidence-copy` 可在期满、撤下、版次切换或清理之后读回原版原文与原回执；清理流程不读写副本快照。
- `cleanup-campus-public-notices`（及 `cleanup-expired-notices`、`reconcile-campus-public-notices` 等别名）按 `cleanup_id` 记录清理作业与每条告示的处置（`active/scheduled/expired/withdrawn`）和确定性回执。同一 `cleanup_id` 与同一输入的重试直接回放已存结果：不新增处置行、不改变回执；同键不同输入返回 409 `cleanup_conflict`。单告示通道 `cleanup-campus-notice` 供 32 路并发清扫使用，回读走 `read-notice-disposition` / `list-notice-dispositions` 等索引查询。

运行环境默认面向可信操作端。外部接入方负责鉴别来访者和编目员身份，并把 `actor`、来源更新与授权操作绑定到真实操作身份。逻辑时钟记录已确认的资料生效切片，日期字段与业务条款按各自定义的刻度处理。

用 `python3 -m service --db state/demo.sqlite3 demo` 可以在全新数据库走完整日班流程。先导入并隔离损坏行，再签发首份回执。更正版在提交审核时暂不影响查询，发布后旧回执失效。后续收窄问题并撤销访问，验证新纪元不能读回之前的引用。重复演示可换一个新的数据库文件。

## 边界与退化

- 纯标点别称进隔离清单，全文和宽字符做归一。
- 明确门牌号的查询不能近似匹配到另一个数字门牌。
- 同一楼区的新名称通过稳定区域标识追溯到曾经使用的叫法。
- 楼区置信度过近时返回候选区域待服务台确认。
- 同一房区只相信其最高公告编号，编号相同但时窗冲突须核查。
- 到访小时落在公告结束端点时返回窗外。
- 窗外仅表示公开公告时窗，回执保留时间和版次。
- 期满应答为 `notice_expired`：只给区间、原因与最后有效时刻，原文走核对通道；旧编号告示不得回退为现行依据。
- 最新告示撤下应答为 `notice_withdrawn`：给出撤下原因与区间，撤下原文不再作为现行答复。
- 未授权公告不能通过旧回执读取。
- 清理重试按作业键幂等：处置不重复新增、回执不变；32 路并发清理 200 条告示时，回读 p95 不超过 1500 毫秒。
- 已签发副本冻结签发时原版原文，后续清理与版次变化不改写副本。
