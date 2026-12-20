#!/bin/sh
# Detached watchdog for sair_agent; launched by test.sh via start-stop-daemon.
while true; do
    pid=$(cat /var/upgrade/sair_agent.pid 2>/dev/null)
    if [ -z "$pid" ] || ! kill -0 "$pid" 2>/dev/null; then
        start-stop-daemon -S -b -m -p /var/upgrade/sair_agent.pid \
            -x /var/upgrade/sair_agent -- /var/upgrade/sair_agent.conf
    fi
    sleep 3
done
