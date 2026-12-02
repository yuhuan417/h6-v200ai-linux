#!/bin/bash
# WiFi AP/STA 二选一维护入口；当前固件/驱动组合不支持 STA+AP 并发。
# 所有服务编排、互斥切换、IP/NAT 与关机清理由 systemd 原生 unit 负责：
#   AP  ↔ hostapd.service (+ dnsmasq.service + 25-wlan0-ap.network)
#   STA ↔ wpa_supplicant@wlan0.service (+ 25-wlan0-sta.network)
# 开机默认模式由 systemctl enable 状态决定（见 boot-mode 子命令）。
set -u

IFACE=wlan0
AP_UNIT=hostapd.service
STA_UNIT=wpa_supplicant@wlan0.service

need_root() { [ "$(id -u)" = 0 ] || { echo "需要 root"; exit 1; }; }
iface_type() { iw dev "$IFACE" info 2>/dev/null | awk '/type/{print $2}'; }

boot_pref() {
    if systemctl is-enabled --quiet "$STA_UNIT" 2>/dev/null && ! systemctl is-enabled --quiet "$AP_UNIT" 2>/dev/null; then
        echo sta
    elif systemctl is-enabled --quiet "$AP_UNIT" 2>/dev/null; then
        echo ap
    else
        echo none
    fi
}

pref_hint() {
    echo "  ℹ 开机默认: $(boot_pref)（wifi-mode.sh boot-mode <ap|sta> 或 systemctl enable 修改）"
}

do_status() {
    echo "=== WiFi 状态 ==="
    iw dev "$IFACE" info 2>/dev/null | sed 's/^/  /'
    echo "--- 链路 ---"
    iw dev "$IFACE" link 2>/dev/null | sed 's/^/  /' || echo "  未关联"
    echo "--- IP ---"
    ip -4 -br addr show "$IFACE" 2>/dev/null | sed 's/^/  /' || echo "  无"
    echo "--- 服务 ---"
    for s in v200ai-bt-late.service "$AP_UNIT" dnsmasq.service "$STA_UNIT" v200ai-ap-watchdog.timer v200ai-bt-pan.timer systemd-networkd.service; do
        printf "  %-30s %s\n" "$s" "$(systemctl is-active "$s" 2>&1)"
    done
    echo "--- 接口类型 ---"
    echo "  $(iface_type)"
    echo "--- 开机默认 ---"
    echo "  $(boot_pref)"
    echo "--- 蓝牙上行 ---"
    if ip -4 -br addr show bnep0 2>/dev/null | grep -qE '[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+'; then
        echo "  bnep0 $(ip -4 -br addr show bnep0 2>/dev/null | awk '{print $3}')"
    else
        echo "  未连接（systemctl start v200ai-bt-pan 或 enable --now v200ai-bt-pan.timer）"
    fi
    echo "--- 路由 ---"
    ip route | head -3 | sed 's/^/  /'
    echo "--- 外网 ---"
    ping -c 1 -W 3 223.5.5.5 >/dev/null 2>&1 && echo "  ✅ 通" || echo "  ❌ 不通"
}

do_sta() {
    need_root
    echo "→ 切换到 STA 模式（$STA_UNIT）"
    systemctl start "$STA_UNIT" || { echo "  ✗ $STA_UNIT 启动失败"; return 1; }

    local i=0
    while [ "$i" -lt 10 ]; do
        iw dev "$IFACE" link 2>/dev/null | grep -q SSID && break
        sleep 2; i=$((i + 1))
    done
    iw dev "$IFACE" link 2>/dev/null | grep -E 'SSID|freq|signal' | sed 's/^/  /'

    local j=0
    while [ "$j" -lt 12 ]; do
        ip -4 -br addr show "$IFACE" 2>/dev/null | grep -qE '[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+' && break
        sleep 1; j=$((j + 1))
    done
    ip -4 -br addr show "$IFACE" 2>/dev/null | sed 's/^/  /'
    if ping -c 1 -W 3 223.5.5.5 >/dev/null 2>&1; then
        echo "  ✅ 外网通"
    else
        echo "  ❌ 外网不通"
    fi
    echo "  🔴 LED: 红（STA 模式）"
    pref_hint
}

do_ap() {
    need_root
    echo "→ 切换到 AP 模式（$AP_UNIT）"
    systemctl start "$AP_UNIT" || { echo "  ✗ $AP_UNIT 启动失败"; return 1; }
    # dnsmasq 由 hostapd.service 的 Wants= 异步拉起，稍等其 active 以便展示
    local i=0
    while [ "$i" -lt 30 ]; do
        systemctl is-active --quiet dnsmasq.service && break
        sleep 0.1; i=$((i + 1))
    done

    echo "  hostapd : $(systemctl is-active "$AP_UNIT" 2>&1)"
    echo "  dnsmasq : $(systemctl is-active dnsmasq.service 2>&1)"
    echo "  接口类型: $(iface_type)"
    iw dev "$IFACE" info 2>/dev/null | awk '/ssid|channel/{print "  " $0}'
    ip -4 -br addr show "$IFACE" 2>/dev/null | sed 's/^/  /'
    echo "  🔵 LED: 蓝（AP 模式）"
    pref_hint
}

# 开机默认模式直接用 systemd enable/disable 表达；手工切换 ap/sta 不改开机默认。
do_boot_mode() {
    case "${1:-}" in
    ap)
        need_root
        systemctl disable "$STA_UNIT" >/dev/null 2>&1 || true
        systemctl enable "$AP_UNIT" >/dev/null
        echo "开机默认模式: $(boot_pref)（已 enable $AP_UNIT）"
        ;;
    sta)
        need_root
        systemctl disable "$AP_UNIT" >/dev/null 2>&1 || true
        systemctl enable "$STA_UNIT" >/dev/null
        echo "开机默认模式: $(boot_pref)（已 enable $STA_UNIT）"
        ;;
    "")
        echo "开机默认模式: $(boot_pref)"
        ;;
    *)
        echo "用法: $0 boot-mode [ap|sta]"
        return 1
        ;;
    esac
}

case "${1:-status}" in
    status)    do_status ;;
    sta)       do_sta ;;
    ap)        do_ap ;;
    boot-mode) do_boot_mode "${2:-}" ;;
    *)         echo "用法: $0 status|sta|ap|boot-mode [ap|sta]"; exit 1 ;;
esac
