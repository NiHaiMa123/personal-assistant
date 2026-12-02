#!/bin/sh
# Install the two single-run Devin terminals, and an isolated owner-only fault sender.
set -eu
root=${1:?development root required}
case "$root" in
    /var/lib/pa-brain/pa-development-20261201) goal=abcd ;;
    /var/lib/pa-brain/pa-qq-continuity) goal=continuity ;;
    *) exit 2 ;;
esac
unit=pa-$goal
test -x "$root/cli-3000.15.14/bin/devin"
test -f "$root/repo/plan.md"
lib=/usr/local/lib/$unit
install -d -m 0755 "$lib"
install -m 0644 deploy/abcd_terminals.py deploy/abcd_alert.py "$lib/"
install -d -o pa-brain -g pa-brain -m 0700 "$root/$goal-run"
install -d -o pa-brain -g pa-qq -m 2750 /var/lib/${unit}-alert
for role in worker monitor; do
    case "$role" in monitor) restart=on-failure ;; worker) restart=no ;; esac
    cat > "/etc/systemd/system/${unit}-$role.service" <<UNIT
[Unit]
Description=${goal} Devin $role terminal
Wants=network-online.target
After=network-online.target
[Service]
User=pa-brain
WorkingDirectory=$root/repo
Environment=PA_GOAL=$goal PA_PROJECT_ROOT=$root HOME=$root/home XDG_CONFIG_HOME=$root/config XDG_STATE_HOME=$root/state XDG_DATA_HOME=$root/data XDG_CACHE_HOME=$root/cache LANG=C.UTF-8 TERM=xterm-256color
BindReadOnlyPaths=/var/lib/pa-brain/.local/share/devin/credentials.toml:$root/data/devin/credentials.toml
ExecStart=/usr/bin/python3 -B $lib/abcd_terminals.py $role
KillMode=control-group
TimeoutStopSec=15
Restart=$restart
RestartSec=10
UMask=0027
[Install]
WantedBy=multi-user.target
UNIT
done
cat > /etc/systemd/system/${unit}-alert.service <<UNIT
[Unit]
Description=Deliver the ${goal} incident to the bound QQ owner
ConditionPathExists=/var/lib/${unit}-alert/incident.json
[Service]
Type=oneshot
User=pa-qq
Group=pa-qq
Environment=PA_GOAL=$goal
LoadCredential=config:/etc/pa-qq/credentials.json
ExecStart=/opt/personal-assistant/qq-venv/bin/python -B $lib/abcd_alert.py
ProtectSystem=strict
ReadWritePaths=/var/lib/pa-qq
PrivateTmp=yes
NoNewPrivileges=yes
UMask=0077
UNIT
cat > /etc/systemd/system/${unit}-alert.timer <<UNIT
[Unit]
Description=Check for undelivered ${goal} fault
[Timer]
OnBootSec=30
OnUnitActiveSec=1min
OnCalendar=*-*-* *:*:00
AccuracySec=2s
[Install]
WantedBy=timers.target
UNIT
systemctl daemon-reload
systemctl enable --now ${unit}-alert.timer ${unit}-worker.service ${unit}-monitor.service
