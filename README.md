# JZ07U Wi-Fi 管理台

供 JZ07U V10 / MSM8916 随身热点使用的轻量管理页面。它运行在已有 Debian 用户空间和原厂兼容内核上，展示实时蜂窝上下行、热点设备拓扑、按日和分设备用量、套餐余量、短信和维护状态。Mihomo 可以按设备选择，命中规则才使用订阅节点。

## 运行环境

- 已能正常拨号和开热点的 JZ07U Debian。默认热点地址为 `192.168.75.1/24`，热点接口为 `softap.0`，蜂窝接口为 `rmnet0`。
- Python 3.9 及以上、PyYAML 6.x，以及设备上可工作的 `ip`、`curl`、`hostapd`、`dnsmasq`、`iptables`。现有脚本使用 `/system/bin/iptables` 和原厂兼容的 Android 库路径。
- 使用代理时，从 [Mihomo 官方发布](https://github.com/MetaCubeX/mihomo/releases) 安装适合设备的 Linux ARMv7 版本至 `/opt/jz07u-proxy/mihomo`。分设备透明代理需要原板内核支持 TPROXY。短信依赖原厂 RIL，`radio/` 里的安装脚本针对已有的 JZ07U 拨号程序。

## 部署

1. 在设备上安装 `python3-yaml`，或按 `console/requirements.txt` 为启动 Python 提供 PyYAML。
2. 将 `console/` 和 `proxy/` 的内容分别复制到 `/opt/jz07u-console` 和 `/opt/jz07u-proxy`。后者应包含 `rules/gfw.mrs`。设置目录和状态文件仅供设备管理员写入。
3. 将 `proxy/config.example.json` 复制为 `/opt/jz07u-proxy/config.yaml`，权限设为 `0600`。该文件使用 JSON 语法。首次订阅从管理台的「代理」页导入。
4. 热点启动后，以 root 运行 `sh /opt/jz07u-console/start.sh`。需要代理和设备自动登记时，通过本机启动程序另行启动 `sh /opt/jz07u-proxy/start.sh`。避免重复启动。控制台入口为 `http://192.168.75.1:8772/`，状态放在 `/var/lib/jz07u-console`。
5. 可选的按键面板脚本为 `proxy/jz07u-panel.py`。安装前按实际机型核对输入事件、LED 和关机命令路径。

管理端将热点局域网视为受信环境，接入热点的设备可能打开管理页，包括短信界面。请仅向受信设备提供热点访问权限。公网和访客网络应与管理端隔离。

## 配套组件

- 树莓派侧的 Magpie Dashboard、远程转发和 ILI9341 显示可见 [raspberry-pi-magpie-console](https://github.com/Hu1i66/raspberry-pi-magpie-console)。启用跨设备入口时，将本项目示例中的 `192.0.2.10` 替换为自己的树莓派地址。Mac 入口模板位于 `tools/mac-launcher.applescript`。
- 规则数据来自 [MetaCubeX/meta-rules-dat](https://github.com/MetaCubeX/meta-rules-dat/tree/54d457cd387fbc64e10b66266406389a669c8156/geo/geosite)。本项目代码使用 MIT，`proxy/rules/` 下的规则数据遵循该目录的上游许可证。
