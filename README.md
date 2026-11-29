# Personal Assistant

单用户、CLI 优先的个人助理项目。项目可以长期运行，但每次模型任务只读自己需要的上下文；模型不是持久状态，也不负责发通知。

### 新会话上下文

由调用者选项目。先为一个事实登记项目内别名，再用自然语言提问：

    python -m assistant_cli remember demo fact 产出时间 上午生成 synthetic-owner
    python -m assistant_cli remember demo alias 产出时间 "早报|日报" synthetic-owner
    python -m assistant_cli context demo "现在几点能看到早报？"
    python -m assistant_cli context demo "改之前几点？" --focus 产出时间 --prior

输出有证据 ID、来源和生效时间，默认不超过 2400 字节（不计行尾）。历史问题需要提供已知事实或时间，查不到返回 no_evidence。别名是明确配置的检索词，不是自动语义推断；没有接入模型。

### 当前版本

Python 3.11+，标准库，不联网、不调用模型、不发 QQ。已有 VPS 服务不受影响。第一版提供项目决定和偏好的版本化记忆、证据登记、发送前二次检查和本地预览队列。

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

## 开发进度

[需求清单与实际验收进度](docs/progress.md)（开发分支）。
