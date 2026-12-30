# H6 V200-AI 封版维护规则

当前驱动方式已封版。没有新硬件证据或用户明确要求，不再恢复 GPIO、SDIO UHS、
蓝牙波特率或 WiFi 第二 BSS 的探索实验。事实来源为 README、docs 和 board/baseline-sha256.json。

## eMMC 与重启

- 改变板上 eMMC 内容必须逐次获人类明确确认；确认前列出文件路径/SHA256、实测设备/偏移、
  耗时与风险、备份和回滚方法。一次确认只覆盖当次操作。用户明确指令优先。
- 写后 sync 并回读校验。
- 重启、关机、断电由用户执行。读取板上状态和修改主机文件不需额外确认。
- bootloader 位于 eMMC 用户区 8 KiB 偏移；不要写 boot0/boot1，不猜测主机 /dev/sdX。
- 刷机全流程在 Linux 环境直接操作 UMS 块设备（先用 `lsblk -o NAME,SIZE,MODEL,TRAN,PARTUUID` 确认 `UMS disk` 与 `8d68c129-01/-02`，严禁猜测 `/dev/sdX`）；U-Boot 已通过 `uboot/patches/0003-v200ai-musb-gadget-reset.patch` 修复外设 USB 热复位，Linux 主机或经 WSL attach 接入均可直接读写，不再依赖 Windows PowerShell。流程见 [docs/bootstrap.md](docs/bootstrap.md) 的第 2、4 步。
- 刷写用最小镜像（紧凑 ext4），避免为空白区写 eMMC；首次启动由 `v200ai-growroot.service` 跑 `resize2fs` 扩容。
  `dd conv=sparse` 后必须跑 `fsck.fat -n` / `e2fsck -fn`，任一报错立即改全量 dd 重写。
- 不因清理文档或重建仓库顺手改动设备驱动、供电、启动链或默认网络。

## 必须保留

- Linux `model="H6 V200-AI"`，首个 compatible=`custom,h6-v200ai`。
- SDIO 150 MHz UHS-I SDR104、4-bit、1.80 V、原 sunxi-mmc；eMMC 150 MHz HS200、8-bit、1.80 V（`vcc-emmc-1v8` + `vcc-pc-supply`，主线 6.1 屏蔽 HS400）；`WL_REG_ON` 为 `PD22`（`wifi-pwrseq`）；`brcmfmac` 配 `kso_enable=0`（保留 SR 寄存器初始化、禁用 KSO 睡眠且 `htclk(off)` 不写 `CHIPCLKCSR=0`，对齐 BSP `config_ap6335.txt` / `bcmdhd`）。
- 蓝牙由 `/etc/modules-load.d/v200ai-hci-uart.conf` 提前加载（文件名严格排在 `v200ai-bt-crypto.conf` 的 `cmac` 与 `v200ai-crypto-rng.conf` 的 RNG 之后；无需 `bt-late` 黑名单或 `sdio-reset`），参数 `v200ai_speed=1500000 v200ai_no_sleep=1`，切速后等待 50 ms，8N2，禁用 `0xfc27` BT LPM 睡眠；`v200ai-wlan-ctl.sh` 的 `prep-ap` / `prep-sta` 通过同步 `hciconfig hci0 </dev/null` 等待 `hci0` 固件初始化完成后再拉起 WiFi，避免 BT `post-patch reset` 撞上活跃 SoftAP。
- 保留 RNG、cmac、IOMMU、USB3 PHY、视频依赖及其加载顺序。
- 保留 CPU 频率与温控默认能力：`sun8i_thermal` → `v200ai_cpufreq` 的加载顺序，阈值只在 DTB（`1000 ms` 原生轮询、`90/95/100/105/110 °C` 分级降频 + `115 °C` critical），模块只调时钟不调压；加载前必须将 `CLK_AXI`（索引 22）设为 `/3` 并回读校验（失败钳位 888 MHz），5 档上限锁定已通过突发切频压测的 1080 MHz（1320/1488 MHz 在固定 `vdd-cpu` 供电下余量不足）；不得去掉 AXI `/3` 保护或启用依赖 PMIC 的 DVFS。
- Type-A USB 网卡保留 CDC-NCM 路径：通过 `blacklist-r8152.conf`（`blacklist r8152` + `install r8152 /bin/false`）禁用 r8152（其 cfgselector 会切到 vendor config 并初始化失败），不删除 Debian 内核包自带文件，只装/加载 mii/usbnet/cdc_ether/cdc_ncm。
- Type-C USB0 保留 OTG 配置：`usb@5100000` 为 `dr_mode = "otg"` 且 `usb@5101000`（`ehci0`）/`usb@5101400`（`ohci0`）为 `status = "okay"`；`/etc/modules-load.d/v200ai-usb0-host.conf` 在 `usbgadget.service` 之前加载 `ehci_platform`、`ohci_platform`，`usbgadget.sh` 绑定 UDC 后将 `/sys/class/udc/$UDCNAME/device/mode` 切回 `peripheral`，且 `/run/usb0-dhcp.conf` 保留 `dhcp-authoritative` 避免宿主重启重枚举等待 DHCP 超时。
- BSP 对齐的 DTS 约束：保持 `pwm@300a000` 为 `disabled`（避免占用 `PD22` `WL_REG_ON`），`PL8` 走 `pwm@7020c00`（`R_PWM`/`s_pwm`）；保持 `i2c@7081400` 禁用且无 `pmic@36`，以固定稳压 `vdd-cpu`/`vdd-gpu` 供 `cpu@0` 与 `panfrost` 使用（不得启用依赖 PMIC 的 CPU DVFS）；保持 `mmc@4020000` 与 `ir@7040000` 禁用，`serial@5000000` 走 `PF2`/`PF4`，`serial@5000c00`（`PD23`/`PD24`）、`i2c@5002400`（`PH5`/`PH6`）、`i2c-gpio`（`PD25`/`PD26`）、`vcc-usb3-vbus`（`PL5`）、`gpio-keys`（`PL2`，不挂 `pinctrl-0` 以避开 `strict` 冲突）、`hdmi-sound`（`i2s@5091000`）与 `watchdog@30090a0`（禁用 `watchdog@7020400`）按封版保留；`PL4`/`PL7` 保留给 `gpio-leds`（默认 `off`）。
- 保留启动载荷加载失败时的 UMS 回落与 initramfs klibc chroot 恢复路径。
- 启动闩用 p1 上的 `guard.bin`：U-Boot 启动前 `fatwrite` 创建，Linux 启动成功后由
  `v200ai-latch.service` 删除（`RequiresMountsFor=/boot/firmware`）；引导失败时闩保留，
  下次上电直接 `ums 0 mmc 1`。`umshold.flag` 已废弃。
- WiFi/BT 固件和 NVRAM 以 SHA256 为准；不要替换成名称相似的固件。

## 排查纪律

- 管理通道优先 USB NCM `192.168.60.1`，AP 是 `192.168.50.1`，两者不同。
- WiFi 可疑时不用 `ip addr show`/`iw station dump` 等 netlink dump，避免 rtnl 死锁；
  使用 sysfs、dmesg 和进程状态。不执行运行中 AP 的 `hostapd -t`。
- 不加载 btsdio、不盲扫 PM/PL GPIO、不创建第二个 BSS。
- 任何 WiFi 运行态试验先备独立 180 秒恢复守护。
- WL_REG_ON/pwrseq 重绑不能当作整板物理冷启动。
- 自建模块严格匹配内核和 vermagic；模块编译只在主机执行，未经确认不安装。

## 公开仓库

只提交最终源码、配置、文档和维护工具。不提交镜像、编译产物、日志、密钥、网络凭据、
配对信息或中间实验。板级固件是唯一例外：`firmware/` 下的 3 个 BCM4335 文件
（`brcmfmac4335-sdio.bin`、`brcmfmac4335-sdio.txt`、`BCM4335A0.hcd`）随仓库提供，
取值以 `firmware/README.md` 的 SHA256 为准。默认 AP 开发密码已公开，不代表私人 STA 密码。
本地恢复材料在仓库外 `../h6-private/`，以及忽略的 `images/`；不得推送这些文件或旧私有历史。
