#!/usr/bin/env python3
"""Check source syntax, local Markdown links, fixed baseline and build products."""
from pathlib import Path
import hashlib
import json
import os
import re
import struct
import subprocess
import zlib

root = Path(__file__).resolve().parents[1]
for p in (root / 'rootfs/usr/local/bin').glob('*.sh'):
    subprocess.run(['bash', '-n', str(p)], check=True)
subprocess.run(['bash', '-n', str(root / 'scripts/build-modules.sh')], check=True)
subprocess.run(['bash', '-n', str(root / 'scripts/build-rootfs.sh')], check=True)
subprocess.run(['sh', '-n', str(root / 'boot/init')], check=True)
for p in [*(root / 'scripts').glob('*.py')]:
    compile(p.read_text(), str(p), 'exec')
for p in [root / 'README.md', root / 'AGENTS.md', *(root / 'docs').glob('*.md'), root / 'firmware/README.md']:
    for link in re.findall(r'\]\(([^)]+)\)', p.read_text()):
        if '://' in link or link.startswith('#'):
            continue
        assert (p.parent / link.split('#')[0]).exists(), (p, link)
baseline = json.loads((root / 'board/baseline-sha256.json').read_text())
for fw_name in ('brcmfmac4335-sdio.bin', 'brcmfmac4335-sdio.txt', 'BCM4335A0.hcd'):
    fw_path = root / 'firmware' / fw_name
    assert hashlib.sha256(fw_path.read_bytes()).hexdigest() == baseline[f'/lib/firmware/brcm/{fw_name}'], fw_name
subprocess.run(['python3', str(root / 'scripts/build-boot.py')], check=True)
dtb = root / 'dist/v200ai.dtb'
assert hashlib.sha256(dtb.read_bytes()).hexdigest() == baseline['/boot/firmware/v200ai.dtb']
roundtrip = subprocess.check_output(['dtc', '-q', '-I', 'dtb', '-O', 'dts', str(dtb)]).decode()
dts_text = (root / 'board/h6-v200ai.dts').read_text()
assert roundtrip == dts_text
assert 'reset-gpios = <0x17 0x03 0x16 0x01>;' in dts_text, 'WL_REG_ON must be PD22'
# Bootstrap rootfs package list: 205 packages, WiFi/BT and USB gadget included.
pkgs = [line.split('#')[0].strip()
        for line in (root / 'rootfs/packages.txt').read_text().splitlines()]
pkgs = [p for p in pkgs if p]
assert len(pkgs) == 204, len(pkgs)
for required in ('firmware-brcm80211', 'hostapd', 'dnsmasq', 'bluez',
                 'wpasupplicant', 'iw', 'rfkill', 'linux-image-6.1.0-54-arm64',
                 'systemd', 'udev', 'kmod', 'initramfs-tools', 'usbutils'):
    assert required in pkgs, required
assert 'linux-image-arm64' not in pkgs, 'kernel meta would pull the newest ABI'
# Partition table: exactly two partitions, p1 128 MiB FAT32, p2 ext4 to the end.
subprocess.run(['python3', str(root / 'scripts/build-mbr.py')], check=True)
mbr = (root / 'dist/mbr.bin').read_bytes()
assert len(mbr) == 512 and mbr[510:512] == b'\x55\xaa'
assert struct.unpack('<I', mbr[440:444])[0] == 0x8d68c129, 'disk signature must keep PARTUUID 8d68c129-0x'
parts = []
for i in range(4):
    e = mbr[446 + i * 16:462 + i * 16]
    ptype = e[4]
    start, count = struct.unpack('<II', e[8:16])
    if count:
        parts.append((ptype, e[0], start, count))
assert len(parts) == 2, parts
(p1_type, p1_boot, p1_start, p1_count), (p2_type, _, p2_start, p2_count) = parts
assert (p1_type, p1_boot, p1_start, p1_count) == (0x0c, 0x80, 2048, 262144), parts[0]
assert p2_type == 0x83 and p2_start == p1_start + p1_count, parts[1]
assert p2_start + p2_count == 14942208, 'p2 must reach the end of the eMMC'
assert b'root=PARTUUID=8d68c129-02' in (root / 'boot/uboot-env.txt').read_bytes()
# p1 metadata image: empty FAT32 head only, 1 KiB clusters, reproducible.
subprocess.run(['python3', str(root / 'scripts/build-p1-meta.py')], check=True)
p1meta = (root / 'dist/p1-meta.bin').read_bytes()
assert len(p1meta) == 1057792, len(p1meta)
assert p1meta[82:90] == b'FAT32   ', p1meta[82:90]
assert p1meta[510:512] == b'\x55\xaa'
assert struct.unpack('<H', p1meta[11:13])[0] == 512 and p1meta[13] == 2, 'expect 1 KiB clusters'
assert struct.unpack('<H', p1meta[14:16])[0] == 32, 'reserved sectors'
env = (root / 'dist/uboot.env').read_bytes()
assert len(env) == 65536 and struct.unpack('<I', env[:4])[0] == zlib.crc32(env[4:])
assert all(token not in env for token in (b'once.flag', b'umshold.flag', b'fatsize'))
# guard.bin is the one-shot boot latch: created by U-Boot, cleared by v200ai-latch.service.
assert b'guard.bin' in env and b'fatwrite' in env
assert b'ums 0 mmc 1' in env
assert b'initrd.img' in env and b'v200ai.dtb' in env
# Verify the final boot script's recovery branches without touching a device.
bootcmd = next(line.split('=', 1)[1] for line in (root / 'boot/uboot-env.txt').read_text().splitlines() if line.startswith('bootcmd='))
stub = '''
fatload() { echo LOAD:"$4"; filesize=1234;
    case "$4" in
      p2ums)     test "$P2UMS" = 1; return $?;;
      guard.bin) test "$GUARD" = 1; return $?;;
    esac
    test "$4" != "$FAIL_FILE"; }
fatwrite() { echo GUARD_CREATED; return 0; }
fatrm() { echo P2UMS_CLEARED; return 0; }
setenv() { export "$1=$2"; }
booti() { if test "$BOOT_FAIL" = 1; then return 1; fi; echo BOOT; return 0; }
ums() { echo "UMS:$3"; return 0; }   # ums 0 <devtype> <devnum>[:<part>]
'''
# p2ums is consumed by fatrm before ums, so a p2-only session can never persist.
# Every case asserts an ordered subsequence of the boot script's output.
for p2ums, guard, fail, boot_fail, wanted in [
    ('1', '1', 'none', '0', ['P2UMS_CLEARED', 'UMS:1:2', 'UMS:1']),
    ('1', '0', 'none', '0', ['P2UMS_CLEARED', 'UMS:1:2', 'GUARD_CREATED', 'BOOT']),
    ('0', '1', 'none', '0', ['UMS:1']),
    ('0', '0', 'none', '0', ['GUARD_CREATED', 'BOOT']),
    ('0', '0', 'Image', '0', ['GUARD_CREATED', 'UMS:1']),
    ('0', '0', 'initrd.img', '0', ['GUARD_CREATED', 'UMS:1']),
    ('0', '0', 'v200ai.dtb', '0', ['GUARD_CREATED', 'UMS:1']),
    ('0', '0', 'none', '1', ['GUARD_CREATED', 'UMS:1']),
]:
    result = subprocess.check_output(['bash', '-c', stub + '\n' + bootcmd],
        env=dict(PATH=os.environ['PATH'], P2UMS=p2ums, GUARD=guard,
                 FAIL_FILE=fail, BOOT_FAIL=boot_fail)).decode()
    lines = result.splitlines()
    seen = iter(lines)
    assert all(any(line == want for line in seen) for want in wanted), \
        (p2ums, guard, fail, boot_fail, wanted, lines)
    if 'BOOT' not in wanted:
        assert 'BOOT' not in lines, (p2ums, guard, fail, boot_fail, lines)
    if 'UMS:1:2' not in wanted:
        assert 'UMS:1:2' not in lines, (p2ums, guard, fail, boot_fail, lines)
    assert ('GUARD_CREATED' in lines) == ('GUARD_CREATED' in wanted), lines
    assert ('P2UMS_CLEARED' in lines) == ('P2UMS_CLEARED' in wanted), lines
uart = (root / 'kernel/bluetooth/hci_bcm.c').read_text()
assert 'msleep(50)' in uart and 'v200ai_speed' in uart and 'v200ai_no_sleep' in uart
bt_conf = (root / 'rootfs/etc/modprobe.d/v200ai-bt-baud.conf').read_text()
assert 'v200ai_speed=1500000' in bt_conf and 'v200ai_no_sleep=1' in bt_conf
sdio_src = (root / 'kernel/brcmfmac/sdio.c').read_text()
assert 'kso_enable' in sdio_src and 'sr_cap' in sdio_src
brcm_conf = (root / 'rootfs/etc/modprobe.d/v200ai-brcmfmac.conf').read_text()
assert 'kso_enable=0' in brcm_conf
for obsolete in ('rootfs/etc/modprobe.d/zz-bt-late.conf',
                 'rootfs/etc/systemd/system/v200ai-bt-late.service',
                 'rootfs/usr/local/bin/v200ai-bt-late.sh'):
    assert not (root / obsolete).exists(), obsolete
# hci_uart 提前加载必须排在 cmac 与 RNG 之后；prep-ap/prep-sta 须经同步 hciconfig 等 BT 就绪。
assert 'v200ai-bt-crypto.conf' < 'v200ai-crypto-rng.conf' < 'v200ai-hci-uart.conf'
hci_uart_load = [line.strip() for line in (root / 'rootfs/etc/modules-load.d/v200ai-hci-uart.conf').read_text().splitlines()
                 if line.strip() and not line.lstrip().startswith('#')]
assert hci_uart_load == ['hci_uart'], hci_uart_load
wlan_ctl = (root / 'rootfs/usr/local/bin/v200ai-wlan-ctl.sh').read_text()
assert 'wait_bt_ready()' in wlan_ctl and 'hciconfig hci0 </dev/null' in wlan_ctl
assert 'btmgmt' not in wlan_ctl, 'btmgmt exits empty under systemd StandardInput=null'
for fn in ('do_prep_ap()', 'do_prep_sta()'):
    body = wlan_ctl.split(fn, 1)[1].split('\n}', 1)[0]
    assert 'wait_bt_ready' in body, fn
# CPU 温控默认能力：源码、加载顺序与内核选项三者必须同时成立。
assert 'obj-m := v200ai_cpufreq.o' in (root / 'kernel/cpufreq/Makefile').read_text()
cooling = (root / 'kernel/cpufreq/v200ai_cpufreq.c').read_text()
assert 'CPUFREQ_IS_COOLING_DEV' in cooling
assert 'of_machine_is_compatible("custom,h6-v200ai")' in cooling
for token in ('V200AI_CCU_CLK_AXI', 'V200AI_BSP_MAX_KHZ', '1080000U',
              'of_clk_get_from_provider', 'cpumask_copy(policy->cpus, cpu_possible_mask)'):
    assert token in cooling, token
assert 'cpufreq' in (root / 'scripts/build-modules.sh').read_text()
modules_load = [line.strip() for line in (root / 'rootfs/etc/modules-load.d/v200ai-cpufreq.conf').read_text().splitlines()
                if line.strip() and not line.lstrip().startswith('#')]
assert modules_load == ['sun8i_thermal', 'v200ai_cpufreq'], modules_load
kconfig = (root / 'kernel/config-6.1.0-54-arm64').read_text().splitlines()
for option in ('CONFIG_CPU_FREQ=y', 'CONFIG_CPU_FREQ_GOV_SCHEDUTIL=y',
               'CONFIG_CPU_FREQ_THERMAL=y', 'CONFIG_THERMAL_OF=y',
               'CONFIG_SUN8I_THERMAL=m'):
    assert option in kconfig, option
# Type-A USB 网卡固定走 CDC-NCM，r8152 不参与。
usbnet_load = [line.strip() for line in (root / 'rootfs/etc/modules-load.d/v200ai-usbnet.conf').read_text().splitlines()
               if line.strip() and not line.lstrip().startswith('#')]
assert usbnet_load == ['usbnet', 'cdc_ether', 'cdc_ncm'], usbnet_load
r8152_bl = (root / 'rootfs/etc/modprobe.d/blacklist-r8152.conf').read_text()
assert 'blacklist r8152' in r8152_bl and 'install r8152 /bin/false' in r8152_bl
# Type-C USB0 OTG：ehci0/ohci0 开启且提前加载，usbgadget.sh 绑 UDC 后切回 peripheral。
usb0_block = dts_text.split('usb@5100000 {', 1)[1].split('};', 1)[0]
assert 'dr_mode = "otg";' in usb0_block, usb0_block
for node in ('usb@5101000 {', 'usb@5101400 {'):
    blk = dts_text.split(node, 1)[1].split('};', 1)[0]
    assert 'status = "okay";' in blk, (node, blk)
usb0_host_load = [line.strip() for line in (root / 'rootfs/etc/modules-load.d/v200ai-usb0-host.conf').read_text().splitlines()
                  if line.strip() and not line.lstrip().startswith('#')]
assert usb0_host_load == ['ehci_platform', 'ohci_platform'], usb0_host_load
usbgadget = (root / 'rootfs/usr/local/bin/usbgadget.sh').read_text()
assert '/sys/class/udc/$UDCNAME/device/mode' in usbgadget and 'echo peripheral > "$MODE_FILE"' in usbgadget
assert '\ndhcp-authoritative\n' in usbgadget
# BSP-aligned mainline DTS hardware definitions (13 items).
for node, expected in (
    ('watchdog@30090a0 {', 'status = "okay";'),
    ('watchdog@7020400 {', 'status = "disabled";'),
    ('pwm@300a000 {', 'status = "disabled";'),
    ('pwm@7020c00 {', 'status = "okay";'),
    ('mmc@4020000 {', 'status = "disabled";'),
    ('ir@7040000 {', 'status = "disabled";'),
    ('i2c@7081400 {', 'status = "disabled";'),
    ('serial@5000c00 {', 'status = "okay";'),
    ('i2c@5002400 {', 'status = "okay";'),
    ('i2s@5091000 {', 'status = "okay";'),
):
    blk = dts_text.split(node, 1)[1].split('};', 1)[0]
    assert expected in blk, (node, expected, blk)
assert 'pmic@36' not in dts_text
assert 'function = "s_pwm";' in dts_text and 'pins = "PL8";' in dts_text
assert 'uart0-pf-pins {' in dts_text and 'pins = "PF2", "PF4";' in dts_text
assert 'uart3-pins {' in dts_text and 'pins = "PD23", "PD24";' in dts_text
assert 'clock-frequency = <0x30d40>;' in dts_text.split('i2c@5002400 {', 1)[1].split('};', 1)[0]
for node in ('vdd-cpu {', 'vdd-gpu {', 'vcc-usb3-vbus {', 'gpio-keys {', 'i2c-gpio {', 'hdmi-sound {'):
    assert f'\n\t{node}\n' in dts_text, node
assert 'gpio = <0x1b 0x00 0x05 0x00>;' in dts_text.split('vcc-usb3-vbus {', 1)[1].split('};', 1)[0]
gpio_keys_blk = dts_text.split('gpio-keys {', 1)[1].split('\n\t};', 1)[0]
assert 'pinctrl-0' not in gpio_keys_blk and 'gpios = <0x1b 0x00 0x02 0x01>;' in gpio_keys_blk
i2c_gpio_blk = dts_text.split('i2c-gpio {', 1)[1].split('};', 1)[0]
assert 'scl-gpios = <0x17 0x03 0x19 0x06>;' in i2c_gpio_blk
assert 'sda-gpios = <0x17 0x03 0x1a 0x06>;' in i2c_gpio_blk
assert 'simple-audio-card,name = "sun50i-h6-hdmi";' in dts_text
# SDIO WiFi 150 MHz UHS-I SDR104, eMMC 150 MHz HS200 (1.8 V), 5-OPP 1080 MHz & cpu-thermal.
mmc1_blk = dts_text.split('mmc@4021000 {', 1)[1].split('sdio-wifi@1 {', 1)[0]
for prop in ('max-frequency = <0x8f0d180>;', 'sd-uhs-sdr50;', 'sd-uhs-ddr50;',
             'sd-uhs-sdr104;', 'cap-sdio-irq;', 'keep-power-in-suspend;'):
    assert prop in mmc1_blk, (prop, mmc1_blk)
vcc_emmc_blk = dts_text.split('\n\tvcc-emmc-1v8 {', 1)[1].split('};', 1)[0]
assert 'regulator-min-microvolt = <0x1b7740>;' in vcc_emmc_blk and 'phandle = <0x48>;' in vcc_emmc_blk
assert 'vcc-pc-supply = <0x48>;' in dts_text.split('pinctrl@300b000 {', 1)[1].split('rgmii-pins {', 1)[0]
mmc2_blk = dts_text.split('mmc@4022000 {', 1)[1].split('};', 1)[0]
for prop in ('max-frequency = <0x8f0d180>;', 'vqmmc-supply = <0x48>;',
             'no-sd;', 'no-sdio;', 'mmc-ddr-1_8v;', 'mmc-hs200-1_8v;'):
    assert prop in mmc2_blk, (prop, mmc2_blk)
opp_blk = dts_text.split('opp-table-cpu {', 1)[1].split('\n\t};', 1)[0]
assert 'opp-1080000000 {' in opp_blk
for gone in ('opp-1320000000', 'opp-1488000000', 'opp-1608000000',
             'opp-1704000000', 'opp-1800000000'):
    assert gone not in opp_blk, gone
cpu_therm_blk = dts_text.split('cpu-thermal {', 1)[1].split('gpu-thermal {', 1)[0]
for token in ('polling-delay-passive = <0x3e8>;', 'polling-delay = <0x3e8>;',
              'temperature = <0x15f90>;', 'temperature = <0x17318>;',
              'temperature = <0x186a0>;', 'temperature = <0x19a28>;',
              'temperature = <0x1adb0>;', 'temperature = <0x1c138>;',
              'type = "critical";'):
    assert token in cpu_therm_blk, token
print('PASS: script syntax, links, DTS/NVRAM, environment CRC, guard.bin latch, one-shot p2ums p2-only UMS, Image/initrd/DTB/booti UMS fallbacks, p1 FAT32 head, '
      'fixed BT configuration, SDIO SDR104/eMMC HS200, CPU frequency/thermal (1080 MHz + AXI /3), USB-NIC CDC-NCM, USB0 OTG/DHCP and BSP DTS alignment')
