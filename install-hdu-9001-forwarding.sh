#!/usr/bin/env bash
sudo bash <<'SETUP'
set -eu
unit=a3u-robotdevhelper-forward.service
cat > "/etc/systemd/system/$unit" <<'UNIT'
[Unit]
Description=A3U RobotDevHelper port forwarding
Wants=network-online.target
After=network-online.target rc-local.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/sbin/sysctl -w net.ipv4.ip_forward=1
ExecStart=/bin/sh -ec ' \
    rule() { \
        /usr/sbin/iptables -w 5 -t nat -C "$$@" 2>/dev/null || \
        /usr/sbin/iptables -w 5 -t nat -A "$$@"; \
    }; \
    rule PREROUTING -d 10.8.0.213/32 -p tcp --dport 9001 \
        -j DNAT --to-destination 10.42.10.11:9001; \
    rule POSTROUTING -d 10.42.10.11/32 -p tcp --dport 9001 \
        -m conntrack --ctstate DNAT --ctorigdst 10.8.0.213 --ctorigdstport 9001 \
        -j SNAT --to-source 10.42.10.10'

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable "$unit"
systemctl restart "$unit"
# Remove the two exact rules from the earlier single-PC configuration.
remove_previous_rule() {
    if /usr/sbin/iptables -w 5 -t nat -C "$@" 2>/dev/null; then
        /usr/sbin/iptables -w 5 -t nat -D "$@"
    fi
}

remove_previous_rule PREROUTING -i wifi_hdu -s 10.7.157.96/32 -d 10.8.0.213/32 \
    -p tcp --dport 9001 -j DNAT --to-destination 10.42.10.11:9001
remove_previous_rule POSTROUTING -o eth_hdu -s 10.7.157.96/32 -d 10.42.10.11/32 \
    -p tcp --dport 9001 -j SNAT --to-source 10.42.10.10

/usr/sbin/iptables -t nat -S | grep -F 9001
SETUP
