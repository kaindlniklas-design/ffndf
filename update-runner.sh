#!/usr/bin/env bash
# Root-owned as installed by install.sh. Root performs only fixed systemd actions.
set -u
user="$1"
app="$2"
[[ "$user" =~ ^[a-zA-Z0-9_-]+$ && "$app" =~ ^/[a-zA-Z0-9._/-]+$ ]] || exit 1
[[ "$(systemctl show ffndf.service --property=User --value)" == "$user" && "$(systemctl show ffndf.service --property=WorkingDirectory --value)" == "$app" ]] || exit 1
worker() { /usr/sbin/runuser -u "$user" -- /usr/bin/python3 -I /usr/local/lib/ffndf/update_worker.py "$app" "$1"; }
recover() {
    if systemctl stop ffndf.service && worker rollback && systemctl start ffndf.service; then
        # Check previous version is actually responding (not merely systemd start accepted).
        for i in {1..20}; do
            if /usr/sbin/runuser -u "$user" -- /usr/bin/python3 -I -c 'import json,urllib.request; assert json.load(urllib.request.urlopen("http://127.0.0.1:8081/health",timeout=1))["ok"]' 2>/dev/null; then
                worker rolled_back; return
            fi
            sleep 1
        done
    fi
    worker failed_rollback
    return 1
}
worker recover
case $? in
    10) recover; exit $? ;;
    0) ;;
    *) worker failed_prepare; exit 1 ;;
esac
if ! worker prepare; then worker failed_prepare; exit 1; fi
if systemctl stop ffndf.service && worker apply && systemctl start ffndf.service && worker verify; then exit 0; fi
recover
