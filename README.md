# Personal Assistant

这是一个通过本人 QQ 单聊使用的私人助理。本人一次只订阅一个套餐，日常聊天和办事都用同一个主脑。希望今天随口告诉它的偏好，过几天真正办事时它还记得。将来停订旧套餐、改用另一家时，仍能沿用自己积累的记忆和工作文件。

## 当前能用什么

VPS 已接通本人 QQ 对话、图片识别、持久工作区、待办、公开资料回看和慢请求最终回复。现有文字入口仍有规则分流，模型通常只拿到最近六轮问答；已有版本化记忆和待办库，但待办标题在 QQ 回包时才填入，主脑还无法据此统筹安排。下面是 2026-12-02 确认的改造方向，供下一轮讨论和验收使用。开发 Goal 已暂停。[上线与验收记录](docs/progress.md)

## QQ 里怎样使用

**唯一固定指令是 `/stop`**，由网关直接中断当前助理执行，即使模型忙也能生效。除此之外，文字、图片和追问都进入同一个主脑。开新对话、改记忆、看待办、取消提醒，都用自己的话表达。助理结合前文理解指代和意图，有歧义才追问。聊天和做事可以在一句话里自然衔接。下文的对话只演示效果，换一种说法也应成立。

## 先做到什么样的记忆

| 产品 | 官方公开的行为 | 本项目要达到的体验 |
| --- | --- | --- |
| ChatGPT dots | Dot 同时利用当前对话与工具结果、相关的 ChatGPT 记忆，以及自己保存的偏好、决定和持续工作笔记。它能检索过去的讨论，也能根据新决定更新笔记。[OpenAI · Tasks and memory](https://learn.chatgpt.com/docs/dots/tasks-and-memory) | 说“还是按我们上周商量的来”，它能找回当时的决定，核对后来有没有改过，再接着做。 |
| Grok Bot | Bot 会自行判断哪些信息值得保存，同一个 Bot 能跨对话使用它们。本人可以直接在聊天里询问它记得什么、纠正或忘记一条记忆。重新开始对话可以保留长期记忆。[Grok Bot · What a Bot remembers](https://docs.x.ai/grok-bot/bots#what-a-bot-remembers) | 随口说出的长期偏好可以在下次生效，一次性的例外只影响当次安排。纠正和遗忘也在原对话里完成。 |

这些资料说明了用户能得到的行为。下表是本项目拟采用的实现，存储与检索方案由项目自己选择。

| 助理要记住什么 | 如何保存、找回和更新 |
| --- | --- |
| 正在聊和正在做的事 | 同一主脑优先续用原生会话，保留消息、图片引用、工具结果、工作文件、任务进度和投递回执。说“接着做”时先核对上一步的产物。 |
| 跨对话仍适用的事实、偏好和决定 | 主脑从自然表达中提取值得沿用的内容，记录来源、适用范围和生效时间。区分本人陈述、助理推断和当次例外；意义不清、会影响实际安排时再问。本人更正后采用新值，问起变化时能解释依据。 |
| 需要时才翻的历史 | 按人、事项、时间和语义找回有关片段或文件，可追到原话。例行回复只载入与当下相关的材料；遇到相互矛盾的记录时，结合来源和时间处理。本人要求忘记的内容要从可召回记忆、摘要和索引中移除，后续检索和换主脑都应遵守。 |
| 换订阅时的数据延续 | 记忆和工作区由项目持有。SQLite 保存事实、待办和修订，Markdown 提供可读索引。换套餐属于两次使用之间的维护操作，选好新主脑后才开始下一段对话。即使旧订阅已经到期，新主脑也能读取有效偏好、既有待办、决定和文件。 |

**本人允许私人资料进入所选云端主脑的上下文。** 聊天历史、记忆、偏好、待办标题、截图和工作文件都可按需读取。用户授权的是助理理解这些内容；向第三方披露或发送仍按具体授权执行。QQ 网关密钥、SSH 私钥和 API 凭据由外层服务持有。源码在 `main` 同步，个人数据保存在运行环境。

## 第一阶段怎样验收

验收覆盖同一个人在不同时间的连续对话。每个例子都应当用不同的自然说法复验。

1. 平时说“周三上午我想留给自己写东西”。隔几天另开对话，只问“这周找个上午安排讨论”，助理能结合待办给出避开周三的时间，并能说清依据。
2. 补一句“这周三破例，可以约”，只改变本周。后来改成“以后把写作挪到周五上午”，下一次规划采用周五；询问原来的安排时能讲清变化。
3. 让当前主脑把当周安排整理成文件并发回本人 QQ。之后说“这个写作习惯不用再记了”，先在当前对话追问，再另开对话让它安排下周；两次都应按仍然有效的偏好回答。
4. 让它处理一张图，中途另发一句补充要求。助理把补充应用到同一件事；执行期间发 `/stop` 能立即中断，后续可自然询问已做了什么、还有什么未完成。

### 四项验收的工程约定（待拍板）

`main` 目前按入队顺序一次执行一轮。暂停和继续可以控制活跃进程，但新消息仍需排队，文件交接和遗忘也缺少下述端到端保证。以下是拟实施的行为。

**1. 做图时还能说话。** QQ 收到新消息后先持久化，用消息 ID 去重。对话接收与任务执行各自推进。工作进程忙时，前台仍可用同一主脑读取活跃任务摘要和最近对话，判断新消息指向什么；只有任务执行者能提交该任务的产物。“把右下角裁掉”追加到原任务；“顺便说下明天几点开会”可以单独答，裁图继续。两张图都可能是“那张”时，只问一句指的是哪张。用户无需选模式。

补充要求写入任务后递增修订号。当前主脑支持运行中插话时就在原会话接收补充，否则在最近一个可确认的步骤边界停下，用已有产物和新要求接着做。提交最终文件或开始发送前，执行端核对修订号。验收时让旧图已经生成、尚未发送，再发来裁图要求，最终只交付裁过的版本。如果发送已经开始，则核对回执并说明哪一版已经发出。

**2. 文件能交付，遗忘能生效。** 工具步骤、产物和回执都归到同一任务编号下。向本人 QQ 发文件或截图时，网关先保存投递编号，再发送并记录回执。验收要模拟 QQ 已接受文件、本机还没写下回执就中断的情形。恢复后标为“结果待核对”，能查证就补回执，查不清就向本人说明，避免重复发送。平台接受与手机实收分别记录。

遗忘作用于所有可能把旧事实带回来的入口，包括检索索引、摘要、缓存、待处理的记忆提取任务和原生会话。处理遗忘时递增记忆版本，阻止旧版本任务回写或发送，清理受影响的派生内容；历史来源按记录 ID 排除相关片段。当前主脑用清理后的上下文重建原生会话，本人可以留在同一个 QQ 对话里继续聊。验收覆盖立即追问、另开对话和重建索引。这项验收衡量助理今后能否继续使用该事实；第三方留存及已交付文件的物理删除需单独核实。

**3. 长期偏好、临时例外和推断各有依据。** 记忆记录保留内容、来源消息、依据类型（本人陈述或助理推断）、适用范围、生效与到期时间，以及它更正或覆盖的记录。本人明确更正偏好时，当轮写入成功后再答复；“本周三破例”按本人时区和具体日期保存有效区间，例外到期后原偏好继续生效。本人说“以后改周五”才更新长期安排。普通聊天也做增量提取，按来源消息和事实去重，允许失败补做。一次客套只能支持当次语境，推断保留来源和不确定性，本人的明确陈述优先。验收时重放同一条消息，并分别在例外生效前、区间内和到期后查询。

**4. 当前主脑能停止和恢复。** 用本人当前订阅的主脑跑一个带图任务，在执行中发 `/stop`。网关立即禁止任务启动新步骤并中断在跑的执行，已进入外部系统的动作保留真实状态。本人之后说“接着做”时，助理先核对文件和回执，再从已确认的步骤继续。这个场景用一个套餐即可验收。

第一阶段只用当前套餐，先跑通记忆写入、召回、更正和遗忘，再验证插话、文件回执和中断恢复。将来实际换订阅时，另做一次空闲迁移检查：结束本次使用，配置新套餐，开始新对话，确认它能读到仍有效的偏好、待办和已有文件，已遗忘的内容继续排除。

## 底座与后续机制

- **一台专属电脑。** 助理拥有持久工作目录、Shell、浏览器、可安装工具的环境和后台进程。QQ 网关负责本人绑定、去重、附件收发和紧急停止，日常决策由主脑完成。
- **能主动交付。** 后台工作可向本人 QQ 报告实质进展，发送文件或截图。本人用自然语言约定唤醒时间、触发条件和通知范围。外层负责投递回执、去重和限流；向第三方发送、付费或删除核心数据时先确认。
- **按需加载自定义能力。** 常驻提示保留助理职责与授权边界。等上述连续对话验收通过，再把日报、优惠追踪、重置公告、授权历史、B 站字幕和手机位置逐项整理成主脑可调用的 Skills 与工具。现有功能保持可用；视频只处理已有字幕，手机接入等本人配合。

## 开发现状与操作参考

完整功能状态见[进度清单](docs/progress.md)。以下保留已有模块的 CLI 用法，供开发和隔离验收使用。QQ 用户只需自然表达。

<details>
<summary>展开开发者 CLI、VPS 验收与各功能示例</summary>

### 新会话上下文

由调用者选项目。先为一个事实登记项目内别名，再用自然语言提问：

    python -m assistant_cli remember demo fact 产出时间 上午生成 synthetic-owner
    python -m assistant_cli remember demo alias 产出时间 "早报|日报" synthetic-owner
    python -m assistant_cli context demo "现在几点能看到早报？"
    python -m assistant_cli context demo "改之前几点？" --focus 产出时间 --prior

输出有证据 ID、来源和生效时间，默认不超过 2400 字节（不计行尾）。历史问题需要提供已知事实或时间，查不到返回 no_evidence。别名是明确配置的检索词，不是自动语义推断；没有接入模型。

### 早期离线 CLI

这组示例使用 Python 3.11+ 标准库，在本地处理合成数据。第一版 CLI 提供项目决定和偏好的版本化记忆、证据登记、发送前二次检查和本地预览队列。

    python -m assistant_cli --help
    python -m unittest discover -s tests -v

以下是合成数据例子。信号的最后一个参数是过期时间（Unix 秒）。示例使用远期日期，真实来源应按对应活动填写短时效。

    python -m assistant_cli remember demo decision 计划 周四处理 synthetic-owner
    python -m assistant_cli recall demo 计划
    python -m assistant_cli remember watch subscription demo-release on synthetic-owner
    python -m assistant_cli signal demo-release confirmed 测试活动已确认 synthetic-evidence 1893456000
    python -m assistant_cli review demo-release
    python -m assistant_cli outbox

事项已经处理可用 remember watch feedback <topic> done synthetic-owner 标记。review-due 可批量生成本地预览；它本身不是调度器。记忆的 scope 是单用户的项目筛选，不是多租户安全边界。remember 只用于所有者明确选择保存的内容；外部网页只能经来源适配器成为证据，不能自行写偏好或订阅。不要在命令行参数里输入密码或敏感信息，shell 历史可能保存参数。

运行数据库在项目之外（Windows 的 LOCALAPPDATA，Linux 的 XDG_STATE_HOME 或 ~/.local/state）。不要上传数据库、日志、位置、聊天记录、备份或凭证。当前忘记命令删除当前数据库里的所有版本，旧的外部备份仍须单独处理。见 [设计与验收清单](docs/architecture.md)。

### VPS 隔离验收

在有用户级 systemd 管理器的 Linux 测试账号下，进入该版本的源码目录运行：

    sh deploy/check-stage.sh

脚本校验服务和定时器模板，在临时 HOME 和状态目录中跑全套测试，再用临时定时器连续唤醒待办复查程序。它核对新生成的预览、未决预约和过期任务，退出时清理自己的定时器和数据。仓库里的系统级模板面向单独的 `pa-task-review` 身份，约定代码目录为 `/opt/personal-assistant/cli`，状态目录为 `/var/lib/pa-task-review`。测试演练使用加速间隔，生产安装和持久启用是单独操作。

### 对话和知识的离线入口

以下命令使用虚构数据。在 Linux 上先运行 `export XDG_STATE_HOME="$(mktemp -d)"` 可将示例与已有状态隔开。

    python3 -m assistant_cli.profile record demo 星图 preference confirmed 简体中文 --source synthetic-owner
    python3 -m assistant_cli.turn_preview demo 星图 '星图更新了吗？' --intent factual

省略 `--intent` 时，对话预览会在本地识别一部分常用问法。加 `--text` 可以直接看短答和出处。例如：

    python3 -m assistant_cli.turn_preview demo 日程 '集合时间跟之前有变化吗？' --text
    python3 -m assistant_cli.turn_preview demo 日程 '昨天 14:00 当时记的集合时间是几点？' --text
    python3 -m assistant_cli.turn_preview demo 工具 'Gemini CLI 最新稳定版是多少？' --public --text
    python3 -m assistant_cli.turn_preview demo 工具 'Copilot Free 每月有多少次代码补全？' --public --text
    python3 -m assistant_cli.turn_preview demo 工具 '这次别联网，Gemini CLI 最新稳定版是多少？' --knowledge-db "$XDG_STATE_HOME/queue.sqlite" --text

带明确时间点的记忆问题按北京时间回看当时的记录。“上一版”可返回原始来源，“有变化吗”会对照前后两个版本。公开问答支持 Codex 和 Gemini CLI 的稳定版，以及 Copilot Free 套餐的月度代码补全上限。`--public` 允许匹配到的问法查询对应的官方来源。回答补全额度时核对官方套餐文档，只有与已复核的版本一致才引用数字，并附上适用条件。个人剩余额度、已安装版本和引用别人的问题不会触发自动查询。可以继续传 `--intent` 和 `--lookup-release` 指定版本路由，自然语言中的明确禁搜和 `--asks-no-search` 对本轮仍然生效。

默认 JSON 输出保留搜索决策、记忆及限长画像。画像独立保存在 `profile.sqlite3`。用 `profile show demo 星图` 查看当前确认项，用 `profile forget demo 星图 preference confirmed` 删除该项各版本。主库、画像、知识队列的备份参数见[恢复说明](docs/recovery.md)。

知识队列的领取和恢复见[队列示例](docs/dialogue-knowledge.md#在独立测试库中复跑)。验收来源核对时，可向测试库入队一条 `fixture-game / v1` 证据，直接运行以下命令，由回放程序负责领取。

    python3 -m assistant_cli.knowledge_queue --db "$XDG_STATE_HOME/queue.sqlite" enqueue e1 fixture-game v1 missing_source 100
    python3 -m assistant_cli.knowledge_replay --db "$XDG_STATE_HOME/queue.sqlite" --catalog catalog.json

`catalog.json` 使用操作者预先核对过的离线摘录。链接作为引用保留，回放不访问网络。以下为单条虚构官方说明。

```json
[{"topic":"fixture-game","version":"v1","kind":"official","published":100,"url":"https://example.invalid/v1","finding":"每轮可用两次"}]
```

回放优先采用该版本最新的官方摘录。只有社区摘录时标为 `community_only`，同级同时间说法不一致标为 `conflict`，缺少来源标为 `missing_source`。结论和领取确认在同一事务保存。与上一次同版结论有实质变化时产生本地 `change_preview`。

### 从提交重建测试版

在本地仓库执行 `python deploy/stage_release.py SSH别名 --verify-public`。该命令从当前提交读取 `deploy/stage-files.txt` 中逐个列明的文件，经 SSH 传入独立目录，先运行合成测试、定时器及离线加密恢复演练，选用 `--verify-public` 时，再用临时定时器实际唤醒知识补查程序两次。首次分别核验 Codex、Gemini CLI 的官方版本，第二次应返回空闲。最后用独立进程核对离线回答里的版本和链接。全部通过后保留在 `~/pa-staging/<完整提交号>`，可从该目录复跑 `sh deploy/check-stage.sh`。测试主机需要 Python 3.11+、GnuPG、tar 和用户级 systemd 管理器。SSH 主机密钥须已核对。

本轮三个独立功能可先分别做无网络合成验收：

    python3 deploy/stage_release.py SSH别名 --oneshot history-autoreview
    python3 deploy/stage_release.py SSH别名 --oneshot bilibili-subtitle
    python3 deploy/stage_release.py SSH别名 --oneshot public-search

三个 oneshot 在临时 systemd 服务内使用合成数据；不连接 QQ、账号或生产数据库，也不下载视频。需要现场公开来源证据时，可在开发 checkout 另行运行 `python3 -m deploy.history_autoreview_oneshot --public`、`python3 -m deploy.bilibili_subtitle_oneshot --public` 或 `python3 -m deploy.public_search_oneshot --public`。这些公开探测只读 GitHub 发行信息、B 站公开视频字幕或公开搜索/文档页面；它们证明当时可用性，不是对第三方接口永久不变的断言。

验收通过且确定最终提交后，具备既有 sudo 委托的发布者可从同一提交单独执行 `python3 deploy/stage_release.py SSH别名 --activate-owner-agent` 更新统一 QQ agent；该命令会检查忙碌轮次、安装对应提交的白名单代码并重启既有服务。回退时使用上一个已知良好提交执行同一发布入口。上述命令是否可执行取决于运维授权；开发分支的本地提交和 oneshot 通过不等于生产已经上线。

本人选定单条旧记录的 operator-only intake 另有独立无网络验收：`python3 deploy/stage_release.py SSH别名 --oneshot history-single-intake`。具体操作员交接、撤销和生产 pending 边界见 [对话与知识自维护设计](docs/dialogue-knowledge.md#本人选定单条旧记录的操作员交接)。

### 普通单聊问题的本机预览

已绑定身份的调用方可以给 `MemoryReplies` 指定 `dialogue_session`，启用当前项目的自然语言记忆查询。也可通过标准输入在本地预览一条虚构事件：

    printf '%s\n' '{"chat_scope":"c2c","chat_id":"fixture","user_id":"fixture","message_id":"demo-1","content":"集合时间？"}' |
      python3 -m assistant_cli.qq_memory --owner fixture --scope demo --dialogue-session demo-session \
        --memory "$scratch/assistant.sqlite3" --receipts "$scratch/qq-claims.sqlite"

输入中的身份字段用于离线回放。实际渠道的调用方须从已验证的事件和绑定配置提供身份。入口输出 `preview`，由调用方决定如何使用。省略 `--dialogue-session` 时沿用原来的“查记忆 / 查旧记忆”命令。可选 `--knowledge-db` 只读本地知识库，以核验时间和原始链接回答 Codex / Gemini CLI 稳定版问题。

当前问题只命中一条记录时，类似“跟之前有变化吗？”的追问会重新读取当前版本和历史证据。临时引用按所有者、项目和会话隔离，十分钟后失效；切换会话、换话题或删除原记录后，需要重新说明名称。去重库保存消息 ID 和短时引用，正文与回答留在本次进程。调用方切换话题时应更换会话键，或将该消息交给预览入口清理引用。

运行 `python deploy/stage_release.py SSH别名 --oneshot qq-dialogue` 可在 VPS 临时目录复跑一段合成对话。该入口只启动一次 systemd oneshot，退出后清理临时文件。

### 公开日报、重置回复和投递核对

在空的测试状态目录中运行以下命令，可生成 `latest.md` 并检查其内容、时间和当天采集记录是否一致。

    scratch=$(mktemp -d)
    python3 -m assistant_cli.public_brief --state-dir "$scratch" run --public
    python3 -m assistant_cli.public_brief --state-dir "$scratch" health

离线复跑可将 `--public` 换为 `--release-file fixture.json`，文件使用 GitHub 稳定版发布响应的 `tag_name`、`html_url`、`draft`、`prerelease` 和 `published_at` 字段。独立入口还有 `collect` 和 `publish`。发布来源失败时返回 2；同日已有的成功版本核验会保留。

公开采集核对 GitHub Copilot 套餐、Google 开发者权益和 Gemini API 定价三份英文文档，并读取 JetBrains 官方 FAQ 中的学生资格、可用产品与续期条件。只有全部相关文档的 SHA-256 与人工复核的版本相符，才更新条目的核对日。Gemini 免费层和 Carbon 限时价共用同一次定价表读取。文档变化或读取失败时，日报撤下该来源的旧金额和条件，保留链接，并在 `offers_to_review` 中列出需复查的文档。报告日期采用北京时间，已截止的优惠从报告中移除。

条款依据见 [GitHub Copilot 套餐](https://docs.github.com/en/copilot/get-started/plans)、[Gemini API 定价](https://aistudio.google.com/docs/pricing)、[Gemini API 可用地区](https://aistudio.google.com/docs/available-regions)、[Google 开发者权益说明](https://developers.google.com/profile/help/benefits?hl=en)和 [JetBrains 学生权益](https://www.jetbrains.com/academy/student-pack/)。

JetBrains 学生包的三个核对点分别见[许可范围](https://sales.jetbrains.com/hc/en-gb/articles/207241195)、[学生资格](https://sales.jetbrains.com/hc/en-gb/articles/11557849416594)和[年度续期](https://sales.jetbrains.com/hc/en-gb/articles/11564534574994)。

`python3 -m assistant_cli.reset_replay --db "$scratch/reset.sqlite" --registry registry.json --posts posts.json` 回放经标注的公开帖子，输出变更预览及上下文缺口数。来源表按产品列出小写账号与角色，例如 `{"codex":{"fixtureofficial":"publisher","fixturereporter":"reporter"}}`。帖子列表包含 `url`、`parent`（根帖填 null）、`product`、`cycle`、`statement`、`summary`、`observed` 和 `expires`。可选 event_type 使用 global_reset 或 banked_credit，同一批次下分别判断。旧输入保留未分类状态。时间为 Unix 秒。产品支持 codex、gemini、antigravity。人工标注的语义支持 context、indirect、announcement、correction、withdrawal。可信采集端负责核对原帖作者、正文和回复链接。回放按产品和批次保留短摘要，补到父帖后再判断回复；发布者确认只表明公开声明。

核对公开来源时，先用以下命令列出待看的链接，再检查原始发布内容。

    python3 -m assistant_cli.reset_sources discover codex
    python3 -m assistant_cli.reset_sources discover gemini
    python3 -m assistant_cli.reset_sources inspect 原文链接

Codex 入口只从公开索引提取 Tibo 的 X 原帖链接。它可能漏掉帖子或回复。Gemini 入口读取 Gemini CLI 官方仓库的最新稳定版说明。检查 X 原帖时会向 X 的公开嵌入接口核对作者、链接和可见正文。回复关系仍需打开原讨论核对。发布说明提到了限额也可能只是修复界面或错误提示，请据原文标注语义。

将 `inspect` 输出的 `original_sha256` 和 `published` 分别填入已审阅条目的 `original_sha256` 和 `observed`。核对父帖后填写 `parent`，给预览设置有效期。把 `--verify-originals` 加到上述回放命令，使用单独的 SQLite 库；Gemini 发行说明的发布者键是 `github:google-gemini/gemini-cli`。入库前会再次读取原文，文字或发布时间变动时本批不写入。入库后只留短摘要、指纹及来源元数据。历史公告到期后仍可核对，公开预览不会据此报告个人到账。

有可信采集端保存的 X Post Lookup v2 JSON 时，可离线核对直接回复关系。导出需包含帖子 ID、正文、`created_at`、`author_id`、`conversation_id`、`referenced_tweets`，并展开作者的 `username` 与 `protected`。长帖应包含 `note_tweet`。工具会检查作者公开可见、直接父帖 ID、正文指纹和发布时间。导出的真实性依赖采集端；事件含义仍由原文审核者标注。[X Post Lookup](https://docs.x.com/x-api/posts/get-post-by-id) · [讨论根帖与回复](https://docs.x.com/x-api/fundamentals/conversation-id)

    python3 -m assistant_cli.reset_sources inspect-lookup lookup.json 原帖链接
    python3 -m assistant_cli.reset_replay --db thread.sqlite --registry registry.json --posts posts.json --x-lookup lookup.json
    python3 -m assistant_cli.reset_replay --db thread.sqlite --registry registry.json --show codex 批次 --event-type banked_credit

使用独立的 `thread.sqlite`。查看单帖时可取得 `parent_id` 和 `conversation_id`；入库只把 `replied_to` 用作直接父帖。结果的 `missing_parent_ids` 列出该批次缺少的帖子，补齐后会重新计算。只读查询 `--show` 会按当前时间和来源名单重算结论，并从每条有效结论列出直至根帖的来源链。遇到发布者更新但尚缺上下文的更正或撤回，会暂缓展示旧结论。原始导出留在本地，不随 Git 交付。

日报结果核对可单独运行 `python3 -m deploy.digest_reconcile --db 测试库 YYYY-MM-DD status`。查证提供方结果后，用 `record 原始attempted值 accepted或not_delivered --reference 证据编号` 记录到准确的当次预约。迟到回执和手工结果矛盾时保留双方依据，重启后仍报告冲突。此入口只操作明确指定的数据库。

### 本人主动分享一次位置

`python3 -m assistant_cli.location_share share --ttl-seconds 600` 从标准输入读取一条 JSON，包含规范 UUID 格式的 `id`、数值 `latitude`、`longitude` 和观察时间 `observed`（Unix 秒）。该本地所有者入口没有设备定位权限。建议用虚构坐标在临时状态目录复跑。

`show` 只在有效期内展示最后一次分享的约略位置和观察时间。`clear` 立即移除坐标并拦截撤销前的迟到输入。时间从观察时起算，最多 24 小时；过期坐标在下次访问时清理。本地防重记录只含 ID 摘要和时间，保留至最长重放期限。独立位置库未接模型、QQ 或备份流程。

Android 分享面板可经 Termux 打开地图标记。手机先显示保留两位小数的坐标，手动确认后才提交给个人 VPS，有效期十分钟。VPS 接收命令和手机端撤销方法见[手机位置分享](docs/phone-location.md)。

</details>
