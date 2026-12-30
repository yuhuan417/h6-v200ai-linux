# H6 V200-AI Linux

Allwinner H6 / IT-LINK IT6335（BCM4335）主板的 Debian Linux 适配与维护基线。
**当前驱动方式已封版**：eMMC 启动、四核、WiFi、蓝牙、USB gadget、Type-A USB host 已工作。
本仓库保留最终配置、驱动源码和构建方法；不包含中间实验脚本、调试日志、个人密钥或整盘镜像。

## 已验证的配置

| 部件 | 封版配置与验证范围 |
| --- | --- |
| SoC / RAM | Allwinner H6，4× Cortex-A53，1 GiB LPDDR3 |
| 系统 | Debian 12 arm64，内核 `6.1.0-54-arm64` / `6.1.190-1` |
| eMMC | 7.13 GiB，根分区 `/dev/mmcblk1p2`，原 sunxi-mmc 驱动 |
| WiFi | brcmfmac，SDIO **50 MHz 单沿 / 4-bit / SD High Speed**，`WL_REG_ON=PD22`，`kso_enable=0` |
| AP | 5 GHz ch149 / VHT80，SSID `v200ai`，地址 `192.168.50.1` |
| 蓝牙 | UART1，**1.5 Mbps / 8N2**；经 `modules-load.d` 提前加载（115200 下载补丁，切速后等待 50 ms），`hostapd` 等待 `hci0` 初始化完成后再起 AP |
| Type-C | MUSB OTG（`dr_mode=otg` + `ehci0`/`ohci0`），开机由 `usbgadget.sh` 切回 `peripheral` 提供 CDC-ACM 串口 `ttyGS0` + CDC-NCM 网络 `192.168.60.1`（`dnsmasq` 开启 `dhcp-authoritative`，宿主重枚举秒获 IP），运行时可写 `/sys/class/udc/*/device/mode` 动态切换 `host`/`peripheral` |
| Type-A | DWC3 + H6 USB3 PHY + xHCI，`vcc-usb3-vbus` 由 `PL5` 高有效常开使能，历史 USB 存储枚举及读取已验证 |
| Type-A USB 网卡 | Realtek RTL8156（`0bda:8156`）走 CDC-NCM 驱动成以太口；厂商模式 r8152 初始化失败，USB2 480 Mbps，以太吞吐未测 |
| 供电 / GPU | 无物理 PMIC（对齐 BSP `axpdummy`）：禁用 `i2c@7081400` 并移除 `pmic@36`，以固定稳压 `vdd-cpu`（`1.10 V`）/ `vdd-gpu`（`1.00 V`）替代；`panfrost`（`1800000.gpu` / `/dev/dri/renderD128`）就绪，无 `devices_deferred` |
| 音频 / 视频 | HDMI 音频 `sun50i-h6-hdmi`（`i2s@5091000` + `simple-audio-card`）；Cedrus / V4L2（`/dev/video0` 注册），IOMMU 与依赖已加载；未做完整编解码性能认证 |
| 串口 / I²C / 外设 | UART0 `ttyS0`（`PF2`/`PF4`）、UART3 `ttyS3`（`PD23`/`PD24`）、I²C1 `i2c-1`（`PH5`/`PH6`，200 kHz）、`i2c-gpio`（`PD25`/`PD26`，alpu）；`R_PWM` `pwmchip0`（`7020c00.pwm` / `PL8`）；物理恢复键 `gpio-keys`（`PL2`）；看门狗 `30090a0.watchdog`；已禁用 TF `mmc@4020000`、红外 `ir@7040000` 与 `7020400.watchdog` |
| CPU 频率/温控 | 外置 `v200ai_cpufreq` 只调时钟：480 / 720 / 816 / 888 MHz，上限不超过启动频率；85 °C 被动降频、100 °C critical |
| locale | 默认 `C.UTF-8`，另提供 `en_US.UTF-8`，SSH 登录无 locale 警告 |

2026-12-30 1 号板冷启动复验（2015 WiFi 固件 `6.30.171.24.64` + `kso_enable=0` + `PD22` + `build 0327` BT HCD + BSP 对齐 DTS + `dhcp-authoritative`）：
AP ENABLED（ch149 VHT80）、蓝牙 `hci0 UP RUNNING`（实际 1500000）、`post-patch reset` 先于 `hostapd` 完成、
HCI/SDIO 错误计数 0、失败单元 0、`devices_deferred` 为空、0 次 `sdio-reset`，`usb0` 链路就绪同秒完成 DHCPACK。
Linux 启动耗时 **20.101 秒**，不含 Boot ROM / U-Boot。
Windows 与手机首次冷启均一次直连 `v200ai` 并完成 4 次握手；历史 AP iperf3 约 127/129 Mbps，仅供参考。

频率与温控是本板默认能力：`sun8i_thermal` 提供温区，`v200ai_cpufreq` 把 CPU 时钟注册成
cooling device 接管 DTB 已有的阈值；因为本板无物理 PMIC（BSP `axpdummy`，仅声明固定 `vdd-cpu`），只降频不调压，
也不改 DTB 和 governor。约束见 [AGENTS.md](AGENTS.md) 的「必须保留」一节。

WiFi 与蓝牙可以共存；**WiFi STA+AP 在当前固件/驱动组合下不可用**。
SDR50 100 MHz 与 DDR50 50 MHz 冷启动均未通过，封版使用单沿 50 MHz。

AP + 蓝牙上行可以同时工作：WiFi 只做热点，外网走 iPhone 的蓝牙 PAN（`bnep0`），
AP 客户端由 NAT 共享这条链路。

## 使用

```sh
ssh root@192.168.60.1
wifi-mode.sh status
wifi-mode.sh ap                # 等价于 systemctl start hostapd
wifi-mode.sh sta               # 等价于 systemctl start wpa_supplicant@wlan0
wifi-mode.sh boot-mode sta     # 切换开机默认（通过 systemctl enable/disable）
systemctl start v200ai-bt-pan  # 单次建蓝牙 PAN 上行（或 enable --now v200ai-bt-pan.timer）
```

WiFi 模式由 `hostapd.service` 与 `wpa_supplicant@wlan0.service` 原生互斥管理（默认 `enable hostapd.service`；STA 失败时经 `OnFailure=hostapd.service` 自动回退 AP，AP 异常则由 `Restart=on-failure` + `prep-ap` 自愈）。

源码快照中的 AP 密码 `v200ai1234` 是公开的开发默认值。部署到其他网络时设置自己的配置；
STA 凭据、SSH 密钥、蓝牙配对记录和完整镜像均不在仓库中。
当前 USB 串口为开发用途 root 自动登录。

## 仓库结构

| 路径 | 内容 |
| --- | --- |
| `board/` | 当前 Linux DTS、已部署关键文件 SHA256 |
| `rootfs/` | 板上实际使用的服务、模块参数、启动与维护脚本 |
| `kernel/` | 与封版匹配的蓝牙、brcmfmac、H6 IOMMU、USB3 PHY、CPU 温控源码 |
| `boot/` | 当前 initramfs `/init`、清理后的常规 U-Boot 环境文本 |
| `uboot/` | 已有 U-Boot 适配补丁与使用的 defconfig；不重刷已工作的 bootloader |
| `firmware/` | 本板 BCM4335 WiFi/BT 固件、NVRAM 和校验清单 |
| `scripts/` | 主机端构建、静态检查和板上只读核验工具 |
| `docs/` | bootstrap 步骤（当前唯一的文档） |

先读 [AGENTS.md](AGENTS.md)。从零搭建、构建和刷写全部见
[docs/bootstrap.md](docs/bootstrap.md)。
本仓库没有自动刷机或自动重启入口。`rootfs/` 是文件快照，不是完整 Debian 根文件系统。

## 许可与来源

项目维护脚本与文档按 GPL-2.0-or-later 提供；Linux、U-Boot 源码保留各文件的原始版权和 SPDX。
第三方固件的许可独立于本仓库，二进制不随源码仓库分发。见 [NOTICE](NOTICE)。
