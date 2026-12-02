# QQ 任务连续性发布说明（host-admin 执行）

本批变更（slice 1-4）已在 VPS 用日常模型 swe-2-high 通过合成验收，但 pa-brain 无 sudo，
无法自行发布。以下命令需要具有 sudo 的 host-admin 在 VPS 上执行。所有路径以提交 SHA 为准，
回滚方式附在每组命令后。

## 1. 主脑服务（pa-owner-agent，切片 1-3）

```sh
cd <staging-bundle>   # stage_release.py 解出的已提交文件树
sudo -n sh deploy/enable-owner-agent.sh <SHA>
```

验证：`systemctl status pa-owner-agent` active；`journalctl -u pa-owner-agent -n 20` 无 acp 报错。
回滚：`sudo -n sh deploy/enable-owner-agent.sh <上一个 SHA>`（脚本自带恢复逻辑）。

注意：新版运行时为每个 QQ 会话驻留一个 ACP 进程；状态在 `state/provider/<session>/`。
首次升级后旧会话无 native 历史，会自动新建，不影响消息收发。

## 2. QQ 文件投递传输（pa-qq-delivery，切片 4）

```sh
sudo -n install -d -o pa-qq -g pa-qq -m 2770 /var/lib/pa-qq-delivery
sed "s|@RELEASE@|/opt/pa-owner-agent/$revision|g" deploy/systemd/pa-qq-delivery.service > pa-qq-delivery.service
sudo -n install -m 0644 pa-qq-delivery.service /etc/systemd/system/
sudo -n systemctl daemon-reload
sudo -n systemctl enable --now pa-qq-delivery.service
```

先将 `revision` 设置为本次完整提交号。投递单元从该版 owner-agent 目录加载代码，沿用正式 QQ 服务的 Python 环境及凭据。发布前保存旧单元和 QQ 入口；回退时从旧提交归档恢复旧服务配置及入口，保留投递账本以便核对。
验证：`journalctl -u pa-qq-delivery -n 20`；登记一笔测试交付后观察 ledger 状态推进。
回滚：`sudo -n systemctl disable --now pa-qq-delivery.service`（ledger 中的行保留，不会重发）。

## 3. 冒烟核对

1. 本人 QQ 发一条普通消息，应收到主脑答复（验证 ACP 驻留会话）。
2. 发 `测试一下文件`，让主脑用 deliver_tool 登记一个小文件，观察
   `/var/lib/pa-qq-delivery/ledger.sqlite` 中状态 registered→uploaded→sent。
3. `/stop` 应中断当前轮次并如实回答。

## 失败处置

任何一步报错：停止后续步骤，按对应回滚命令恢复，保留 journalctl 输出。
