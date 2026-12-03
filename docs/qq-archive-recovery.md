# 将 QQ 附件账本纳入加密备份

旧五库密文可照常用本版本恢复。新归档在原来的私有路径 JSON 中加 `qq-delivery`，生产默认路径是 `/var/lib/pa-qq-delivery/ledger.sqlite`。只能填齐旧五个键（`assistant`、`profile`、`knowledge`、`digest`、`qq-claims`）或全部六个键，不接受任意路径打包，也不把工作区、帐号、密钥或任何数据库提交到 Git。

- 封存前由接收方独立确认完整公钥指纹。发送端使用已核验的公钥，不接触接收方私钥。留存 `seal` 的密文 SHA-256、完整 Git 修订号、收件指纹和库数，核对的是既定接收渠道上的回执。
- 接收端运行 `python3 -m assistant_cli.backup_archive restore` 时，交接回执是六库就在旧参数上加 `--expect-stores 6`；五库用 `--expect-stores 5`。恢复目的地必须是仓库外一个新目录。恢复的 QQ 账本位于 `stores/qq-delivery/ledger.sqlite`。
- 恢复出的库只能用于复核。不要把它拷贝到生产路径或移除隔离标记。按现有说明，用 `python3 -m assistant_cli.qq_delivery_recovery --recovered <隔离库> --current <较新的独立库>` 比较记录；QQ 接受回执不等于客户端实收。账本缺少证据也不代表可以重发。
- 单库由 SQLite 在线备份保证一致读点；多个库先后捕获，不代表同一事务时刻。可恢复到生产的一致切点需要先规划写入暂停、工作区副本与核验，以及切换和回滚。此版本未覆盖这一切点，未创建、转移或切换真实备份。
