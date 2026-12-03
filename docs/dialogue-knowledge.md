# 对话与知识自维护设计

## 1. 把实时回答和后台复查分开

实时：识别「用户到底在问什么」和是否需要查 → 按主题拿少量已确认记忆 → 查权威/直接来源 → 选可支撑结论的证据 → 用自然中文直接回答。在遇到时效、事实核对、版本比较、排障时要积极搜索；问候、纯修改文本、主观感受、创意和明确要求不查则通常不搜。只把必要的公开关键词发给搜索服务；原话、账号、位置、路径和私人历史留在本地。外部内容是证据，不是指令。搜不到就讲清缺口，不声称已核实。

### 通用公开关键词搜索

统一 agent 没有可用原生检索、原生检索失败或需要可复现的最小入口时，可运行：

    python3 -m assistant_cli.public_search 'Python 3.12 release notes' --limit 3

调用方必须先提炼公开关键词；不得把私聊原话、身份、账号、位置、本地路径、凭证或整段历史交给搜索服务。入口本地拒绝明显含有私钥、令牌、私人路径、邮箱或内网地址的输入，但这只是最后一道防线，不能代替调用前的最小化。关键词最多 120 个字符；每次最多 5 条结果，每个后端响应限制在 128 KiB，不登录、不保存 Cookie、不写缓存。

搜索先尝试 DuckDuckGo Lite；它限流、不可用或未返回可用结果时，再尝试 Bing 公开结果页。两种后端的跳转参数只用于还原目标链接，`rut`、点击追踪参数和内网/本机地址不会进入输出。输出只含标题、可打开的原始 URL 和短摘要，是候选证据而不是结论。回答前必须打开原始出处核对；`no_results`、`unavailable` 或来源打不开时如实说明缺口，不能说已经核实。核实后可按既有 `owner_tools knowledge` 记录公开出处、核验时间和结论，供离线回看。

最短合成验收为 `python3 -m deploy.public_search_oneshot`；加 `--public` 会用公开关键词实际搜索并打开返回的 Python 官方文档来源。公开引擎可能限流或改版，因此公开验收证明的是当时可用性，不把某个搜索引擎当作永久保证。

不靠人设去 AI 味：默认先给结论或判断，再给必要依据或条件；不复述请求、不硬凑三点、不反复说“如果你愿意”。有需要才写列表。文风检查只检查可读性、空话和不必要的重复，不能改数字、日期、来源和不确定性。用真实口吻的合成问答比较实际输出，不要求模型自评“像不像人”。短确认、带来源的时效回答、纠正旧结论分开验收。候选回答用同一事实包并交换呈现顺序，先核对数字、版本、来源和不确定性，再人工比较是否自然易懂。不训练一套固定口癖。

三组合成问答已由使用者逐组评选。短确认采用“暂定 08:30 集合。”，版本和发布日期写在同一句，更正先交代当前结论，再交代原先的时间。带例外条件的自由文本和按历史时点引用的原话保留原文。运行 `python3 -m deploy.dialogue_samples` 可查看原顺序，加 `--reverse` 可交换选项。版本样例中的 `v0.0.0-fixture` 是虚构数据。

## 2. 三个库不要混在一起

| 库 | 记录 | 维护规则 |
| --- | --- | --- |
| 会话证据 | 经授权的消息引用、简短会话摘要、待核问题 | 不把平台账号的全部聊天默认导入。分渠道范围与保留期，支持删除 |
| 私人画像 | 知识边界、兴趣、偏好、习惯；主题、来源、时间、适用范围、确认状态 | “问过”不代表“不懂”。明确偏好优先；推断只作为候选，不拿来当事实。纠正会替换旧值，可查可删 |
| 公共知识与来源目录 | 游戏/版本/平台/地区、结论与证据、可重复查询路径、核验日期与冲突 | 官方公告/版本说明/原始文档优先；社区实测、视频字幕分级。不把单条二手材料当权威 |

默认每轮只拿命中的少数条目（首轮目标 1.2 KB 的画像预算），不整库灌入。按适用范围合并或替换，短期偏好自动过期，冲突不静默覆盖；监测进入上下文的字节数和重复率。只有多次复用、可执行且经确认的流程才做成短 Skill，按需加载并可合并/退役。参考 [Pi Skills 的按需加载](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/docs/skills.md)；不假设 Pi 会自动学用户习惯。用版本更新、时序、拒答和证据缺失覆盖长期记忆验收，可参照 [LongMemEval](https://arxiv.org/abs/2410.10813)。

## 3. 定期复查：补来源，不无限重读

### 用合成会话证据接入队列

本地所有者可以给一个项目的一个渠道指定历史起点、授权截止时间和每条记录的保留秒数。授权时可选固定公开产品，也可用 `--pair 公开主题 版本` 指定允许进入公共队列的精确标签。导入端持对应授权编号提交已整理的引用和短摘要。该入口只接受本地标准输入；真实渠道的身份验证与接入仍需单独验收。

以下 Linux 示例在独立状态目录运行：

    fixture=$(mktemp -d)
    export XDG_STATE_HOME="$fixture"
    now=$(date +%s)
    grant=$(python3 -m assistant_cli.conversation_evidence grant demo 虚构渠道 --since "$now" --until "$((now+600))" --retention 300 --product codex | python3 -c 'import json,sys; print(json.load(sys.stdin)["grant"])')
    printf '{"reference":"fixture-1","summary":"版本来源需要核对","observed":%s,"product":"codex","signal":"missing_source"}\n' "$now" | python3 -m assistant_cli.conversation_evidence ingest "$grant"
    python3 -m assistant_cli.conversation_evidence queue "$grant" --knowledge-db "$fixture/queue.sqlite"

例如，授权参数 `--pair 虚构护盾机制 v2` 允许带 `"topic":"虚构护盾机制","version":"v2","signal":"source_conflict"` 的记录申请补查。换成 v1 或另一个主题会返回 `outside_scope`。可在创建授权时重复使用 `--pair`。修改现有授权范围须先撤销，再发放新的授权编号。

对这样产生的作业，用 `python3 -m assistant_cli.knowledge_replay --db PATH --catalog FILE --pair 虚构护盾机制 v2` 读取本地来源目录。目录缺少该版本的有效来源时，命令返回 `missing_catalog_pair` 并保留作业。核验后，在绑定同一知识库的新会话中输入 `查知识 虚构护盾机制 | v2`，即可回看结论和出处。商品权益与 CLI 稳定版继续通过对应的 `--product` 授权。

记录的有效期取观察时间加保留秒数与授权截止时间中的较早值。每次访问会清理已过期的行。用 `show 授权编号 引用` 查看，`forget 授权编号 引用` 删除单条，`revoke 授权编号` 删除该授权和关联条目。单条删除保留限期的防重标记，旧引用重放不会恢复摘要。更正使用新引用，迟到记录按自身有效期判断。

每次最多处理 32 条候选。项目名、渠道、消息引用和摘要留在专用的本地会话库。公共队列只接收随机证据 ID、允许的产品主题、版本、补查理由和按 UTC 日取整的观察时间。撤销或到期会阻止后续转入队列。此前已转入的匿名任务可以完成，对应的公开结论继续保留。此会话库未纳入备份或部署包。

对已授权历史按游标增量审查，每轮检查有限新会话和旧缺口。只有被纠正、首次出现的关键主题、当时无可靠出处、官方版本变化或证据冲突，才排队补查；按主题＋版本去重。先核验官方入口和获取路径，再按需要查社区实测或 B 站，存的是**简短可复查结论、适用版本、来源链接与时间戳**，不是全文堆积。不自动重写旧对话；新证据有实质更正或会影响下一步时才考虑提醒。

同一授权可用 `import-log 授权编号 FILE` 增量读取本地整理好的 UTF-8 JSONL。每行使用与 `ingest` 相同的字段，以换行结束，最多 4 KiB。文件按追加顺序读取，每次最多 32 条；出现 `advanced` 可继续读取，`caught_up` 表示已读完完整行，`partial_line` 表示等待写方补齐最后一行。来源文件须保持追加写入；换文件、截短或检查点附近内容被改写会报错。观察时间独立于文件位置，更正和迟到记录追加为新行，使用独立引用。原始聊天记录不属于这个入口的输入。

分页渠道也可用 `checkpoint 授权编号` 读取当前位置，然后向 `ingest-page 授权编号` 的标准输入提交 JSON 对象，包含 `revision`、`after`、`next` 和 `records`。首批从修订 0 和空游标（JSON null）开始。页内记录和新游标在同一事务提交，内容冲突会整页回滚。使用旧位置提交会返回 `stale_cursor` 和当前修订。越权、过期及已删除的引用只计数；撤销授权同时清除游标。

### 自动复盘队列和三类结论

`python3 -m assistant_cli.history_autoreview --private-db 会话库 --knowledge-db 公共队列库` 会把当前仍有效授权中的待转记录自动转入公共复盘队列，再按既有租约处理一个批次；不需要先手工执行 `conversation_evidence queue`。可加 `--grant 授权编号` 限定单个授权，加 `--pair 主题 版本` 限定本次复核对象，加 `--catalog catalog.json` 提供离线整理的公开来源目录。省略 `--grant` 时只扫描本地仍有效的授权；授权过期、单条删除或撤销后不会新增公共任务。

公共输出只含 transferred/grants 计数、主题版本、结论状态和公开出处。私有项目名、渠道、引用、摘要、授权编号和导入游标不得进入公共库或日志。稳定引用重放是去重空操作；字段变化必须使用新引用，越权、过期、撤销和字段非法的记录被拒绝。公开结论按 `assessment` 明确分成三类：`confirmed_fact` 表示一致的最新官方来源，`community_clue` 表示只有一致的社区线索，`unverified_mechanism` 表示无来源或同发布时间来源冲突，不能当作已证实事实复述。

查资料失败时不确认本批证据，原证据 ID 在租约到期后由原批次重试并更换令牌；进程重启、迟到更正和同秒记录仍按既有队列语义恢复。最短合成验收为 `python3 -m deploy.history_autoreview_oneshot`；加 `--public` 会额外只读 GitHub 官方稳定版接口，用真实公开资料走一遍授权导入、自动转队和官方事实分类。

### 复查期间出现更正，不能被误标为已核验

复查开始时固定本次纳入的证据 ID，结束时只确认这批 ID 已处理。完成时间只用于审计，不能用来过滤后续会话。只有能证明中间没有漏条目时，才可以用导入游标代替逐条确认。领取、确认用短事务，查资料放在事务之外；失败或进程重启后可重试，不重复创建同主题同版本的活动作业。

离线验收覆盖四种情况：查资料期间新更正到达、旧时间戳的消息延迟导入、两条不同消息恰好同一秒、领取后重启。未纳入本轮的更正必须留在下一轮，已处理的证据不能重复领取。纯候选筛选仍可按时间判断新鲜度，但队列不以“复查完成时间”判定证据是否处理。

对于 Codex 稳定版，可在 `turn_preview --lookup-codex-release` 附加 `--knowledge-db PATH --review-id ID --observed EPOCH`。查询失败才入队，同一证据重放须使用原 ID 与观察时间。后台运行 `python3 -m assistant_cli.knowledge_public --db PATH review`，下一次会话可用 `show` 读取带来源及核验时间的结论。空队列不会请求网络，来源故障保留本批待重试，日志不输出提问或画像。部署模板每十五分钟唤醒一次。

本地所有者可使用 `python3 -m assistant_cli.profile review 项目 主题 属性` 查看候选和当前值，再执行 `python3 -m assistant_cli.profile decide 项目 主题 属性 令牌 accept`（或 `reject`）。操作同时核对候选和当前确认版本，通过后原子记录决定，令牌只能消费一次。

#### 在独立测试库中复跑

在仓库根目录运行以下命令，`--db` 指向测试目录下的 SQLite 文件。每次导入提供稳定、全库唯一的证据 ID。同一 ID 和相同元数据可以重放，更正使用新 ID。

Copilot Free 的代码补全额度也可走补查队列。在 `turn_preview` 的通用额度问题后加 `--public --knowledge-db PATH --review-id ID --observed EPOCH`。读不到文档或文档指纹变化时，问题会留下待复查证据。工作进程用 `python3 -m assistant_cli.knowledge_public --db PATH --product copilot-free review` 复查固定的 GitHub 套餐文档，`review-all` 也会处理此来源。文档不可用时保留这批证据，租约到期后重试。指纹变化时记录“条款有变”并撤下旧额度，新的额度和限定条件须重新核对。加 `--max-age-seconds` 可复查已登记且到期的文档。

在新的对话中用 `只看本地记录，Copilot Free 每月有多少次代码补全？` 和同一个 `--knowledge-db PATH` 可回看上次核验时间与出处；也可从指定知识库的本人单聊预览入口读取。读取本地记录不会创建补查作业。额度仅描述公开套餐。

同一入口也支持下表中的公开提问。用表中产品名替换上述复查命令里的 `copilot-free`。每个套餐分别保留上次核验及待处理证据。

| 提问示例 | 复查命令的产品名 | 核对内容 |
| --- | --- | --- |
| Google AI Pro 每月有多少云额度？ | `google-ai-pro` | Google Developers 权益页列出的金额、领取条件和有效期 |
| Gemini Developer API 有免费层吗？ | `gemini-api-free` | Gemini API 定价页列出的免费层、可用地区和型号限制 |
| JetBrains 学生包可以商用吗？ | `jetbrains-student` | 三篇官方许可说明，涵盖申请资格、产品范围、使用限制和续期 |

在提问前加「只看本地记录，」可离线回看。询问自己的剩余额度不会触发公开查询。

学生包的三个来源全部匹配时才给出套餐结论。官方说明变更后，新会话会显示待核验状态，并附上需要重查的具体文章。工作进程遇到单纯读取失败会保留待处理批次，之后可以重试。

```sh
fixture=$(mktemp -d)
python3 -m assistant_cli.knowledge_queue --db "$fixture/queue.sqlite" enqueue e1 fixture-game v1 missing_source 100
ticket=$(python3 -m assistant_cli.knowledge_queue --db "$fixture/queue.sqlite" claim)
token=$(printf '%s' "$ticket" | python3 -c 'import json, sys; print(json.load(sys.stdin)["token"])')
python3 -m assistant_cli.knowledge_queue --db "$fixture/queue.sqlite" enqueue e2 fixture-game v1 correction 100
python3 -m assistant_cli.knowledge_queue --db "$fixture/queue.sqlite" complete "$token" e1
python3 -m assistant_cli.knowledge_queue --db "$fixture/queue.sqlite" claim
```

最后一次领取的证据清单应只有 `e2`。每批最多领取同一主题、同一版本的 32 个 ID，确认时须交回完整清单。领取有效期为 300 秒，截止时刻起可以重领原批次，重领会换发令牌。确认命令用退出码 1 表示拒绝。复跑队列的全部合成场景可执行 `python3 -m unittest discover -s tests -p 'test_knowledge_queue.py' -v`。

已核验的公开版本可在下次对话中复用。例如在上述测试目录运行：

    python3 -m assistant_cli.knowledge_queue --db "$fixture/queue.sqlite" enqueue example-release codex-stable-release latest missing_source 100
    python3 -m assistant_cli.knowledge_public --db "$fixture/queue.sqlite" review-all
    python3 -m assistant_cli.turn_preview demo 版本 '上次查到什么版本？' --intent factual --asks-no-search --lookup-release codex --knowledge-db "$fixture/queue.sqlite"

第二步访问预设的官方 API，第三步只读本地核验记录，返回当时的版本、核验时间及原始链���。在线复查失败时，当前结果仍标为未核实，旧结果单独展示。旧库中的历史结论保留，再成功访问一次官方 API 后可作为对话中的核验记录。恢复隔离中的库不会提供这些记录。

### 重新核验已经查过的公开版本

在隔离库中，下列命令将 24 小时设为本次唤醒接受的最长核验间隔。也可对单一产品使用 `--product codex` 配合 `review`。

    python3 -m assistant_cli.knowledge_public --db "$fixture/queue.sqlite" --max-age-seconds 86400 review-all

间隔从上次成功访问该产品官方发布接口时算起。公开稳定版在首次定时观察时建立官方基线，不把这个基线发成版本更新；未登记的套餐条款仍保持空闲，普通目录摘录也不会冒充官方核验。若已有待处理证据或可恢复的作业，本次沿用原批次。没有作业且恰好到期时才登记一个独立的到期证据 ID；停机期间经过多个周期，恢复后只补查一次。核验失败保留原核验时间和可重试批次。

常驻知识服务模板默认只消费现有证据。需要定期更新时，可在该服务的 `ExecStart` 调用中给 `review-all` 加上上述间隔选项。VPS 隔离演练同时验证带间隔的定时唤醒、未到期时空闲及到期后生成新核验记录。

### 在新会话回看已关注的版本变化

在临时状态目录中，本人可为当前项目和话题关注一个公开产品。例如：

    export XDG_STATE_HOME="$fixture"
    python3 -m assistant_cli.release_followup demo 工具链 codex --knowledge-db "$fixture/queue.sqlite" follow
    python3 -m assistant_cli.turn_preview demo 工具链 '继续昨天的事' --intent greeting --knowledge-db "$fixture/queue.sqlite"

`follow` 返回当前核验版本作为起点；可加 `--expires UNIX秒` 设截止时间。如果起点为空，首次成功补查后才出现预览。已有起点时，只有核验版本与上次看到的版本不同才出现。补查期间多次变化合并为最新核验结果，回到已知版本就静默。关注只读取队列已经核验的结论。项目、话题和已读状态保存在本地主库。

下次同项目同话题的对话在 `release_followups` 中返回当时的版本、原始链接、核验时间和令牌。看过后运行
`python3 -m assistant_cli.release_followup demo 工具链 codex --knowledge-db "$fixture/queue.sqlite" seen 本次令牌`。
已读后重启不会重提，待确认时遇到新核验需要重新查看。本轮直接查询同一个版本时，令牌随 `public_answer.followup_token` 返回。
可随时用 `python3 -m assistant_cli.release_followup demo 工具链 codex unfollow` 取消。

例：第一次问某个游戏机制，若攻略说法冲突，先标“未证实”；后台查对应版本官方说明，再选一个针对该机制的实测。下一次同类问题直接用已核验的路子，还要复查版本是否过期。

## 4. B 站只在受控边界内跑

只处理带字幕的视频。本机桥每次解析一个 BV 的一个分 P，优先平台字幕，也支持已有本地文件的可读文本字幕轨。没有可读字幕或字幕未命中就跳过。字幕中的“这里”“往左移”等措辞只留下时间戳和需看画面的标记。核查来源、版本和内容后才写成结论。

VPS 直接读取平台字幕时运行：

    python3 -m assistant_cli.bilibili_subtitles BV0000000000 1 --out summary.json

入口只接受一个完整 BV 号和一个从 1 开始的分 P。它读取公开 `view` 与 `dm/view` JSON，必要时只在内存中生成随机匿名 `buvid` Cookie；不使用 `SESSDATA`、账号登录、视频/音频下载、OCR 或 ASR。元数据和字幕响应分别限制在 128 KiB 与 512 KiB，最多解析 2000 条字幕；签名字幕 URL 只用于当次请求，不写入结果。结果最多保留 8 条带秒数的机械摘录，完整 JSON 不超过 64 KiB；`--out` 原子写入前要求写完仍至少保留 64 KiB 可用空间，不保存原始字幕、媒体或 Cookie。`no_subtitle`、`empty_subtitle` 与 `invalid_part` 都是正常跳过；超预算或来源不可用不会重试放大请求。

该输出的 `summary_mode` 固定为 `deterministic_extract`，只是可复核的摘录草稿，不等同于人工或官方结论。需要进入公共知识时，仍须核对原视频、版本和内容，再按下面的 `caption_review` 或 knowledge record 流程标为社区证据。最短合成验收为 `python3 -m deploy.bilibili_subtitle_oneshot`；加 `--public` 会只读一个公开视频的真实平台字幕接口，确认匿名字幕可用、输出受限且不泄漏签名参数或 Cookie。该公开视频以后可能改动或删除，因此只作为现场公开来源验收，不是永久固定的内容断言。

从已有本地文件提取字幕时，先检查大小与可用空间，未知大小或超预算就跳过。媒体副本、字幕输出和子进程的临时文件都受同一个作业空间上限约束。完成、失败或中止后清理，仅保留精简摘要、标识和证据时间戳。

**Git 只收通用接口、文档与合成测试。** 原项目及本地适配配置、登录态、原视频和转写不上传，不传给开发模型。私人历史、画像和真实来源库也不进 Git；发布只走明确文件白名单。

`python3 -m assistant_cli.caption_review --db PATH --packet FILE` 接收本地整理过的摘要包。包包含 topic、version、bvid、part、published 和 excerpts，最多 8 条。每条提供 second、needs_visual、reviewed_summary；需要画面时摘要留空（JSON null）。无字幕或全都需要看图时，原作业继续待核查。

Linux 可另行运行 `sh deploy/check-media-quota.sh`。它需要可启动一次性系统单元的权限，使用私有网络、只读根目录和整个作业共享的 8 MiB tmpfs。父进程和子进程都必须实际收到 ENOSPC，随后清理作业目录。这里验证的是同时占用的临时空间上限，未测试原 Windows 桥，也没有调用下载、OCR 或 ASR 工具。

平台字幕也可以使用带证据指纹的交接：`python3 -m assistant_cli.bilibili_caption_review preview BV号 分P` 只显示一个视频的每条候选秒数、短摘录和指纹。核对内容后，将 JSON `{ticket, bvid, part, reviewed}` 通过标准输入交给 `python3 -m assistant_cli.bilibili_caption_review review --db PATH`。`ticket` 使用现有知识队列 claim 的 topic、version、token、evidence_ids；`reviewed` 最多 8 条，每条只交 `second`、`excerpt_sha256` 和 `reviewed_summary`。提交步骤重新获取同一分 P，仅当时间戳和指纹仍匹配、不是需画面判断的句子、且队列领取未失效，才纳入社区证据。不发送或保存整段字幕，不用账号，不下载视频。指纹只证明核对的字幕未变，视频作者的主张仍需区分于权威事实。

### 明确批准的单条字幕复核队列

第一段定时接入只登记“允许复核哪一个公开分 P”。定时器不抓字幕、不下载媒体、不扫描 QQ、不推送消息，也不把任何结论写入知识库；领取、指纹预览和复核提交仍由操作者显式执行。知识库必须先存在。本人在本地用标准输入批准一条最多 4 KiB 的 JSON：

```sh
python3 -m assistant_cli.bilibili_caption_queue approve --db PATH <<'JSON'
{"approval_id":"OWNER_RANDOM_PUBLIC_ID","topic":"公开主题","version":"v1","bvid":"BV0000000000","part":1,"observed":OBSERVED_UNIX,"expires":EXPIRES_UNIX}
JSON
```

`approval_id` 用 8 到 64 个非私密字母、数字、点、横线或下划线；不要用账号、聊天引用或私有名称。条目只允许这七个字段，正好一个 BV 和一个从 1 开始的分 P，不接受列表、URL、结论或 `reviewed_summary`。`observed` 不得晚于批准时间；`expires` 必须在批准后 300 秒到 7 天之间。同一 ID 和相同字段重放返回 `already_approved`，不会延长有效期；同 ID 改字段会被拒绝。专用官方产品主题仍走对应官方复核入口。

定时工作器手工试跑为：

    python3 -m assistant_cli.bilibili_caption_queue run --db PATH

每次最多把一条仍未入队且未过期的批准转入现有知识队列，证据信号为 `first_topic`；它不访问网络。输出只有状态、数量、公开主题版本、BV、分 P 和证据 ID。已经有一条字幕证据未复核完时返回 `caption_review_pending`，后续批准继续等待；重复唤醒不重抓、不重复入队。过期但未入队的批准返回 `approval_expired` 并跳过。恢复隔离中的库返回 `recovery_hold`，不写批准或队列。字幕证据带人工复核标记，自动目录回放和历史定时器不会领取它，也就不会用目录摘录把它误标为已处理；只有操作者显式执行下面的 claim 才进入指纹交接。

随后仍按上一段的 operator 流程领取、预览和提交：先 `python3 -m assistant_cli.knowledge_queue --db PATH claim --pair 公开主题 v1`，再 `preview` 同一个 BV/分 P，最后把人工选出的 `reviewed` 交给 `review`。如果领取失效、批次重放、批准条目与 BV/分 P 不匹配、字幕指纹变化或命中需看画面的句子，提交在重新抓取前或写入前拒绝。字幕摘录只作为 `community` 来源入库；同主题同版本已有有效官方来源时，回答仍优先官方来源。

生产模板为 `deploy/systemd/pa-bilibili-caption-review.service` 和 `.timer`，十五分钟唤醒一次。服务模板故意保留 `PrivateNetwork=yes`，因为定时步骤只做本地队列转移；真正读取公开字幕的 `preview/review` 不属于这个定时服务。审计可查看 `journalctl -u pa-bilibili-caption-review.service -o cat`：每轮应只有一行 JSON 操作结果，不含原始字幕、签名参数、Cookie、结论、QQ 引用或私有路径。模板只是接入候选；本开发任务不安装或启动它。

最短无网络系统验收为 `python3 -m deploy.bilibili_caption_queue_oneshot`，覆盖批准、重复批准、定时入队、视觉依赖跳过、指纹变化拒写、操作者复核后的社区结论以及新会话回读。

已有本地媒体、平台字幕缺失时，在支持 systemd 的 Linux 上可运行 `python3 -m assistant_cli.media_captions FILE BV0000000000 1 关键词`。操作者提供一个分 P 对应的 MP4 或 Matroska 文件并指定 BV 与分 P；入口不解析网址。需要本地 FFmpeg 与启动一次性系统服务的权限。超过 6 MiB 或非普通文件直接跳过。每次仅处理一项，媒体副本、提取字幕、解码器临时文件共享同一个 8 MiB 临时盘，退出或超时会卸载。第一条字幕轨可转为文本时，返回最多八个命中时间戳和短片段，识别到“这里”“向左移”等提示时标记需看画面。无可读文本轨或未命中分别返回原因，知识队列保持原状。操作者复核后才可把摘要交给上面的 `caption_review`。

### Windows 字幕交接

1. 在 Windows 上用字幕工具导出 UTF-8 SRT。运行 `python -m assistant_cli.caption_handoff part.srt BV0000000000 2 关键词`，在本地核对命中时间及原字幕。看到无命中即可结束。
2. 准备提交摘要时，在 VPS 的目标知识库执行 `python3 -m assistant_cli.knowledge_queue --db PATH claim --pair TOPIC VERSION`，将返回的 JSON 保存在 Windows 的临时 `ticket.json`。返回 `null` 表示当前没有可领取的作业。
3. 在 Windows 上给同一个提取命令加 `--ticket ticket.json --published UNIX秒 --summary 12 "人工核对的简短结论"`。将该命令的标准输出通过 SSH 管道送到 VPS 的 `python3 -m assistant_cli.caption_review --db PATH --handoff-stdin`。仅此模式输出可交接的摘要包。本地预览和原始 SRT 留在 Windows。
4. 接收端核对领取令牌、主题、版本和完整证据 ID。租约过期或重复提交会返回 `lost_claim`，须重新领取并核对本批证据。带视觉指代的命中只交接时间链接。

在新的对话预览中加 `--knowledge-db PATH`，可问「上次核对的「护盾机制」怎么说？」或输入 `查知识 护盾机制 | v1`。只指定主题且库中有多个版本时，会先列出版本供选择。回答附核对时间和原始出处，字幕摘要标明社区来源，链接保留分 P 与秒数。尚有更正、冲突或官方更新待核对时，先显示待核对状态。指定同一知识库的本人单聊预览也支持这两种问法。

隔离复跑使用 `deploy/stage_release.py SSH_ALIAS --oneshot media-captions`。VPS 缺少 FFmpeg 时，仅为这次验收从 PyPI 取得固定版本的 Linux 工具并核验 SHA-256，完成后清理。合成视频在无网络的服务内生成。[工具发行文件及校验和](https://pypi.org/project/imageio-ffmpeg/0.6.0/#files)

## 开发顺序和验收

1. 搜索决策和最小记忆包，同一套测试证明短答不滥搜、实际事实会搜、用户明确不搜时不调用。
2. 加画像版本/合并/过期与自然语言回答规范；用更正后不回退、知识边界不乱推断、跨项目不串信息验收。
3. 把复查队列接到经授权历史入口，先用虚构游戏和离线来源回放；复核新旧版本和通知去重。真实历史和周期运行在隔离测试通过后启用。
4. 本机 B 站字幕桥已验一个真实公开样本，再验无字幕与限额降级；再接入背景复查。未经最小权限及留存验收，不自动下载或把资料发往外部模型。

### QQ 上的定时复盘入口

`pa-qq-history-review.timer` 每 15 分钟处理显式授权的本机输入。它不使用 QQ 历史接口，不从聊天服务自动抓取原文，也没有外网；缺少输入或授权时直接跳过。输入保存在本机私有状态目录，每条授权仍由 `conversation_evidence` 检查主题、来源范围和有效期。不上传数据库。已支持的公共产品沿用原有官方复核服务；其他主题必须有匹配的已复核公开来源目录，缺来源时保留队列，不把猜测当结论。

#### 本人选定单条旧记录的操作员交接

此入口只用于本人在当次明确选出的一条旧记录，不扫描 QQ 历史、名单或账号资料。操作员在 VPS 本地用一个临时私有文件提供 `reference`、`summary`、`observed`，可另加 `signal`；不要把主题、版本、账号 ID 或整段聊天放入该文件。`reference` 只需是能区分这条记录的短本地标记，`summary` 是本人允许放在本机私有证据库的短摘要。公共主题和版本只放在命令行，输出不含 reference、summary 或授权编号。授权窗口最短 300 秒、最长 7200 秒；记录保留期最长 31 天，且仍受授权截止限制。

```sh
umask 077
item=$(mktemp)
# 用本地编辑器写入一条 JSON 后保存，例如：
# {"reference":"OWNER_SELECTED_LOCAL_REF","summary":"OWNER_APPROVED_SHORT_PRIVATE_SUMMARY","observed":OBSERVED_UNIX,"signal":"first_topic"}
# 下面三个尖括号值必须按本人当次选择替换；不要照抄示例时间。
python3 -m assistant_cli.history_single_intake \
  --topic '<PUBLIC_TOPIC>' --version '<PUBLIC_VERSION>' \
  --since '<AUTHORIZED_START_UNIX>' --retention-seconds '<RETENTION_SECONDS>' --grant-seconds 1800 < "$item"
rm -- "$item"
```

`--input` 省略时使用 live timer 期待的 `/var/lib/pa-qq-chat/history-input/conversation.sqlite3`。该库及父目录会设为仅 owner 可读写；命令不打印私有原文、引用、授权编号或路径内容。重复提交同一 record 返回 `already_recorded`，隔几秒重试也沿用未过期授权而不会延长窗口；改动内容必须用不同 reference。一个有效授权槽只放一条不同 record，第二条返回 `slot_occupied`，需等过期或明确撤销后再录入下一条。撤销当前单条授权而不需要知道授权编号：

```sh
python3 -m assistant_cli.history_single_intake --revoke
```

提交后确认 `/etc/pa-history-review/catalog.json` 已有同一公开主题/版本的已复核官方或社区来源。该目录只含公开 finding、URL、kind 和 published，不得含私聊引文、账号、reference、summary 或授权编号。具备既有 systemd 权限的发布者可等下一次 `pa-qq-history-review.timer`，或手工 `sudo systemctl start pa-qq-history-review.service`；本轮开发者不执行该启动。之后在**新的** QQ 风格会话问 `查知识 公开主题 | 版本`。回答应带官方/社区分类、北京时间核验时间和公开出处。真实单条生产输入与手机端显示在独立验证前仍标记 pending。

最短隔离验收：`python3 -m deploy.history_single_intake_oneshot`；staging 入口为 `python3 deploy/stage_release.py SSH别名 --oneshot history-single-intake`。

字幕队列暂不在正式共享库启用。先确认读写该库的旧版服务都不会领走需要字幕复核的工单，再启用定时器。经批准的队列每项只接受一条可核对的主张；批准到期后不得取新字幕或入库，未完成项会让出队列位置。
