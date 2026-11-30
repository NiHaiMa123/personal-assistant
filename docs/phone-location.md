# 从 Android 分享一个地图标记

在 Android 分享面板选 Termux。手机会显示地图标记的约略经纬度和十分钟有效期；输入 `y` 后，接收端才会收到保留两位小数的坐标、分享时间和随机编号。直接回车即可取消。打开分享入口的时间是这次标记的观察时间。坐标来自使用者选择的地图点，入口不采集设备 GPS。

OpenStreetMap 可在分享时勾选「包含标记」，生成含 `mlat` 和 `mlon` 的完整链接。Google 地图支持 `https://www.google.com/maps/search/?api=1&query=纬度%2C经度`。使用明确经纬度；只有地图中心、含地点 ID 或需要跳转的短链都不会提交。格式依据 [OpenStreetMap 分享说明](https://wiki.openstreetmap.org/wiki/Homepage) 和 [Google Maps URL 说明](https://developers.google.com/maps/documentation/urls/get-started)。

## 安装分享入口

手机需有 Termux、Python 3 和 OpenSSH。在 Termux 中进入本项目目录后执行以下命令。Termux 收到分享链接时会把它作为第一个参数传给这个脚本。[Termux 分享入口实现](https://github.com/termux/termux-app/blob/master/app/src/main/java/com/termux/app/api/file/FileReceiverActivity.java)

    mkdir -p "$HOME/bin"
    ln -s "$PWD/deploy/termux-url-opener" "$HOME/bin/termux-url-opener"

如果已有同名入口，保留它，在原脚本中将支持的地图链接交给本项目的 `deploy/termux-url-opener "$1"`。仓库需放在手机的 Termux 私有目录。

## 配对个人接收端

手机与 VPS 时间需同步。手机使用专用 Ed25519 密钥。可在 Termux 用 `ssh-keygen -t ed25519 -f "$HOME/.ssh/pa-location-device"` 创建，私钥留在手机，公钥用于接收端配对。取得接收端 Ed25519 主机公钥文件后，从 VPS 管理控制台等独立途径核对它的 SHA256 指纹。

在 Termux 中执行以下命令，替换接收用户、主机名、公钥文件和指纹。程序核对指纹后，在 Termux 用户的 `.ssh/pa-location.d` 中一次性生成手机专用 SSH 配置和主机公钥记录。分享与撤销都会使用这份配置。已经手工配置 `pa-location` 的设备可以继续使用原有 SSH 别名。

    python3 -m assistant_cli.location_pairing phone --host vps.example.org --user pa-location --identity "$HOME/.ssh/pa-location-device" --host-key receiver-host.pub --fingerprint 'SHA256:已独立核对的指纹'

在 VPS 的独立接收用户下，用手机公钥生成受限授权行。将示例目录替换为实际代码目录及接收用户的私有状态目录。

    python3 -m assistant_cli.location_pairing receiver-key --device-key phone-device.pub --code-dir /opt/pa-location --state-dir /var/lib/pa-location/state

该命令只输出一行授权。配对时将这一行加入接收用户的 `authorized_keys`，可保留已有授权。该密钥只可提交一次分享或撤销请求，服务端仅回传处理状态。接收用户可用 `XDG_STATE_HOME=/var/lib/pa-location/state python3 -m assistant_cli.location_share show` 查看仍有效的标记。从授权文件移除对应公钥行即可撤销设备今后的连接权限。

## 撤销

手机端在项目目录运行 `python3 -m assistant_cli.phone_location clear` 并确认，即可撤销截至发起撤销时的分享。送达较晚的撤销会保留之后才分享的新位置。手机未取得回执时会提示结果未知；原标记仍受十分钟有效期限制。
