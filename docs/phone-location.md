# 从 Android 分享一个地图标记

在 Android 分享面板选 Termux。手机会显示地图标记的约略经纬度和十分钟有效期；输入 `y` 后，接收端才会收到保留两位小数的坐标、分享时间和随机编号。直接回车即可取消。打开分享入口的时间是这次标记的观察时间。坐标来自使用者选择的地图点，入口不采集设备 GPS。

OpenStreetMap 可在分享时勾选「包含标记」，生成含 `mlat` 和 `mlon` 的完整链接。Google 地图支持 `https://www.google.com/maps/search/?api=1&query=纬度%2C经度`。使用明确经纬度；只有地图中心、含地点 ID 或需要跳转的短链都不会提交。格式依据 [OpenStreetMap 分享说明](https://wiki.openstreetmap.org/wiki/Homepage) 和 [Google Maps URL 说明](https://developers.google.com/maps/documentation/urls/get-started)。

## 安装分享入口

手机需有 Termux、Python 3 和 OpenSSH。在 Termux 中进入本项目目录后执行以下命令。Termux 收到分享链接时会把它作为第一个参数传给这个脚本。[Termux 分享入口实现](https://github.com/termux/termux-app/blob/master/app/src/main/java/com/termux/app/api/file/FileReceiverActivity.java)

    mkdir -p "$HOME/bin"
    ln -s "$PWD/deploy/termux-url-opener" "$HOME/bin/termux-url-opener"

如果已有同名入口，保留它，在原脚本中将支持的地图链接交给本项目的 `deploy/termux-url-opener "$1"`。仓库需放在手机的 Termux 私有目录。

## 配对个人接收端

手机端使用固定 SSH 别名 `pa-location`。在 Termux 的 SSH 配置中，为该别名指定个人 VPS 地址、接收用户和手机专用密钥的 `IdentityFile`。先独立核对主机公钥指纹，再写入该设备的 `known_hosts`。手机端与 VPS 时间需同步。接收端仅需 Python 3 和本项目代码。

在独立的接收用户下，把手机专用公钥限定到下面的命令。将示例目录替换为实际安装位置。SSH 公钥行的形式如下，尖括号处填写手机公钥：

    restrict,command="cd /opt/pa-location && exec /usr/bin/python3 -B -m assistant_cli.location_share receive" ssh-ed25519 <手机公钥>

接收端从标准输入读取一次请求，只回传处理状态。私有库保存在该接收用户的状态目录。项目并未安装此公钥或修改 VPS 的 SSH 服务。接收用户可用 `python3 -m assistant_cli.location_share show` 查看仍有效的标记。

## 撤销

手机端在项目目录运行 `python3 -m assistant_cli.phone_location clear` 并确认，即可撤销截至发起撤销时的分享。送达较晚的撤销会保留之后才分享的新位置。手机未取得回执时会提示结果未知；原标记仍受十分钟有效期限制。
