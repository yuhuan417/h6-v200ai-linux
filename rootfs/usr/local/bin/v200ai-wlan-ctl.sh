#!/bin/bash
# v200ai-wlan-ctl.sh — BCM4335 WiFi 硬件 quirk 薄胶水，供 systemd unit 调用。
#
# 子命令：
#   prep-ap     等板载蓝牙 hci0 初始化完成，确保 wlan0 处于健康的 managed 状态（异常时 sdio-reset）
#   ready-ap    等 hostapd 进入 state=ENABLED → 触发 networkd 配 192.168.50.1/NAT → 亮蓝灯
#   cleanup-ap  hostapd 停机/关机时切回 managed（避免下次开机 SDIO 不枚举）；超时强杀跳过 iw
#   prep-sta    wpa_supplicant@wlan0 启动前等旧 hostapd 退出、等 hci0 就绪、切回 managed（EAGAIN 时 sdio-reset）
#   led-sta     亮红灯（STA 指示）
#   check-ap    AP 固件假死探活（hostapd ENABLED 且 iw info 有 channel 行），异常时重启 hostapd
set -u
export LC_ALL=C

IFACE=wlan0
AP_IP=192.168.50.1
LED_RED=/sys/class/leds/v200ai:red:power/brightness
LED_BLUE=/sys/class/leds/v200ai:blue:status/brightness

led_ap()  { echo 0 > "$LED_RED" 2>/dev/null || true; echo 1 > "$LED_BLUE" 2>/dev/null || true; }
led_sta() { echo 1 > "$LED_RED" 2>/dev/null || true; echo 0 > "$LED_BLUE" 2>/dev/null || true; }
led_off() { echo 0 > "$LED_RED" 2>/dev/null || true; echo 0 > "$LED_BLUE" 2>/dev/null || true; }

# 固件假死时 iw 退出码仍是 0，只有 channel 行消失或阻塞超时。
wifi_alive() {
    timeout 2 iw dev "$IFACE" info 2>/dev/null | grep -qE '^[[:space:]]*channel [0-9]'
}

# BCM4335 是 combo 芯片，BT post-patch reset 若落在 SoftAP 激活之后会打坏认证/关联接收路径。
# 内核 ~1.5s 即创建 serial0-0；hciconfig hci0 走同步 ioctl（不受 systemd StandardInput=null
# 影响），固件下载与 post-patch reset / 0xfc27 禁用完成前为 DOWN INIT RUNNING 且地址全 0，
# 完成后跳为非零 BD Address 且无 INIT 标志（后续即使手动 hciconfig hci0 down 也不再阻塞）。
bt_ready() {
    local out
    out=$(timeout 2 hciconfig hci0 </dev/null 2>/dev/null) || return 1
    grep -q 'BD Address:' <<< "$out" || return 1
    grep -q 'BD Address: 00:00:00:00:00:00' <<< "$out" && return 1
    grep -qw 'INIT' <<< "$out" && return 1
    return 0
}

wait_bt_ready() {
    [ -e /sys/bus/serial/devices/serial0-0 ] || return 0
    command -v hciconfig >/dev/null 2>&1 || return 0
    if bt_ready; then
        return 0
    fi
    echo "[wlan-ctl] 等待板载蓝牙 hci0 完成固件初始化..."
    local i
    for ((i=1; i<=100; i++)); do
        sleep 0.2
        if bt_ready; then
            echo "[wlan-ctl] hci0 已就绪（等待 $((i / 5)).$(((i % 5) * 2))s），继续拉起 WiFi"
            return 0
        fi
    done
    echo "[wlan-ctl] 警告: 等待 hci0 就绪超时（20s），继续拉起 WiFi"
}

reset_to_managed() {
    local need_reset=0
    if ! [ -e "/sys/class/net/$IFACE" ] || ! wifi_alive; then
        need_reset=1
    else
        ip link set "$IFACE" down 2>/dev/null || need_reset=1
        if [ "$need_reset" = 0 ]; then
            iw dev "$IFACE" set type managed 2>/dev/null || need_reset=1
        fi
    fi

    if [ "$need_reset" = 1 ]; then
        echo "[wlan-ctl] $IFACE 无响应或切 managed 被拒，触发 sdio-reset"
        /usr/local/bin/sdio-reset.sh --no-stop || return 1
        local i
        for i in 1 2 3 4 5; do
            wifi_alive && break
            sleep 1
        done
        wifi_alive || { echo "[wlan-ctl] sdio-reset 后固件仍无响应"; return 1; }
    fi
    ip link set "$IFACE" up
}

do_prep_ap() {
    wait_bt_ready
    reset_to_managed
}

do_ready_ap() {
    local i ready=0
    for ((i=0; i<200; i++)); do
        if hostapd_cli -p /run/hostapd -i "$IFACE" status 2>/dev/null | grep -q '^state=ENABLED$'; then
            ready=1
            break
        fi
        pgrep -x hostapd >/dev/null 2>&1 || break
        sleep 0.1
    done
    [ "$ready" = 1 ] || { echo "[wlan-ctl] hostapd 未进入 state=ENABLED"; return 1; }

    # systemd 252 变更无线模式后需显式 reconfigure，networkd 才会切到 25-wlan0-ap.network
    networkctl reconfigure "$IFACE" >/dev/null 2>&1 || true
    ready=0
    for ((i=0; i<50; i++)); do
        if ip -4 -br addr show "$IFACE" 2>/dev/null | grep -q "$AP_IP"; then
            ready=1
            break
        fi
        sleep 0.1
    done
    [ "$ready" = 1 ] || { echo "[wlan-ctl] $IFACE 未获得 $AP_IP"; return 1; }

    led_ap
}

do_cleanup_ap() {
    led_off
    # 若 hostapd 因固件卡死在 rxctl 被 TimeoutStopSec=3 强杀，跳过 iw 避免关机/停机再卡 2.5s
    if [ "${SERVICE_RESULT:-}" = "timeout" ]; then
        echo "[wlan-ctl] hostapd 停机超时（固件可能卡死），跳过 iw 清理"
        return 0
    fi
    [ -e "/sys/class/net/$IFACE" ] || return 0
    ip link set "$IFACE" down 2>/dev/null || true
    iw dev "$IFACE" set type managed 2>/dev/null || true
    ip link set "$IFACE" up 2>/dev/null || true
    networkctl reconfigure "$IFACE" >/dev/null 2>&1 || true
}

do_prep_sta() {
    # AP → STA 切换时等旧 hostapd 退出（与 hostapd.service 的 TimeoutStopSec=3 对齐）
    local i=0
    while pgrep -x hostapd >/dev/null 2>&1 && [ "$i" -lt 35 ]; do
        sleep 0.1
        i=$((i + 1))
    done
    wait_bt_ready
    reset_to_managed || return 1
    networkctl reconfigure "$IFACE" >/dev/null 2>&1 || true
}

do_check_ap() {
    if hostapd_cli -p /run/hostapd -i "$IFACE" status 2>/dev/null | grep -q '^state=ENABLED$' \
        && wifi_alive; then
        return 0
    fi
    echo "[wlan-ctl] AP 不健康（hostapd 状态或固件无应答），触发 hostapd 重启"
    systemctl restart --no-block hostapd.service
}

case "${1:-}" in
    prep-ap)    do_prep_ap ;;
    ready-ap)   do_ready_ap ;;
    cleanup-ap) do_cleanup_ap ;;
    prep-sta)   do_prep_sta ;;
    led-sta)    led_sta ;;
    check-ap)   do_check_ap ;;
    *)          echo "用法: $0 prep-ap|ready-ap|cleanup-ap|prep-sta|led-sta|check-ap" >&2; exit 2 ;;
esac
