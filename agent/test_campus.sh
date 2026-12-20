#!/bin/sh
# Zhiban 1X boot hooks: loopback-only xwebd, campus auth, and network control agent.
if [ -x /var/upgrade/xwebd ]; then
    cd /var/upgrade && ./xwebd -d
fi
if [ -x /var/upgrade/ipgw_boot.sh ]; then
    /var/upgrade/ipgw_boot.sh &
fi
# Watchdog starts and keeps sair_agent alive; asynchronous and non-blocking.
if [ -x /var/upgrade/sair_agent_watchdog.sh ]; then
    start-stop-daemon -S -b -m -p /var/upgrade/sair_agent_wd.pid \
        -x /var/upgrade/sair_agent_watchdog.sh -- /var/upgrade/sair_agent_watchdog.sh
fi
/var/upgrade/boot_watchdog.sh
