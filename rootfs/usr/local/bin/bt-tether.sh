#!/bin/bash
# bt-tether.sh — 用已配对的 iPhone 走蓝牙 PAN（NAP）给板子提供外网。
#
# bnep0 的 DHCP 由 /etc/systemd/network/25-bnep0.network 自动接管；
# AP 客户端 NAT 与转发由 /etc/systemd/network/25-wlan0-ap.network 原生处理；
# 周期重试由 v200ai-bt-pan.timer + v200ai-bt-pan.service 驱动。
set -u

IFACE=bnep0
CONF=/etc/v200ai-bt-tether.conf

log() { echo "$(date '+%F %T') $*"; }

BT_ADDR=""
if [ -r "$CONF" ]; then
    BT_ADDR=$(sed -n 's/^BT_ADDR=//p' "$CONF" | tr -d ' \t\r' | head -1)
fi
if [ -n "${BT_ADDR_OVERRIDE:-}" ]; then BT_ADDR=$BT_ADDR_OVERRIDE; fi
[ -n "$BT_ADDR" ] || { log "缺少 $CONF 里的 BT_ADDR=<iPhone MAC>"; exit 1; }
DEV="/org/bluez/hci0/dev_$(echo "$BT_ADDR" | tr ':' '_')"

pan_connected() {
    busctl get-property org.bluez "$DEV" org.bluez.Network1 Connected 2>/dev/null | grep -q "true"
}

[ -e /sys/class/bluetooth/hci0 ] || { log "hci0 不存在：蓝牙尚未初始化"; exit 1; }

if pan_connected && [ -e "/sys/class/net/$IFACE" ]; then
    log "PAN 已连接，跳过 Connect"
else
    # 手机热点没开时 BlueZ 可能等 ~60 s；12 s 足够一次寻呼+协商，失败交给下次 timer
    if ! timeout 12 busctl call org.bluez "$DEV" org.bluez.Network1 Connect s nap >/dev/null 2>&1; then
        log "Network1 Connect nap 失败（iPhone 热点没开 / 不在范围？）"
        exit 1
    fi
    log "PAN nap 已建立（$BT_ADDR）"
fi

for _ in $(seq 1 100); do [ -e "/sys/class/net/$IFACE" ] && break; sleep 0.1; done
[ -e "/sys/class/net/$IFACE" ] || { log "$IFACE 没有出现"; exit 1; }

# 25-bnep0.network 会自动发起 DHCP；等地址到位（若 3s 还没地址则主动 reconfigure 一次）
for i in $(seq 1 200); do
    ip -4 -br addr show "$IFACE" 2>/dev/null | grep -qE '[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+' && break
    [ "$i" = 30 ] && networkctl reconfigure "$IFACE" >/dev/null 2>&1 || true
    sleep 0.1
done
if ! ip -4 -br addr show "$IFACE" 2>/dev/null | grep -qE '[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+'; then
    log "$IFACE 没拿到地址"
    exit 1
fi

/usr/local/bin/net-dns.sh "$IFACE" || log "DNS 设置失败"
log "上行就绪: $(ip -4 -br addr show "$IFACE" | awk '{print $3}') 路由: $(ip route show default | head -1)"
