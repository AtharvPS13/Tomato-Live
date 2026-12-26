#!/usr/bin/env bash
# Serial runs on one host. Each invocation of rehearse.sh owns a fresh database.
set -euo pipefail
cd "$(dirname "$0")/.."
export ENABLE_IDLE_WAKEUPS=true ENABLE_RATE_LIMITS=false ENABLE_ROUTE_BATCHING=true
export ENABLE_SURGE_WAKEUPS=true GEMINI_API_KEY="" LIMIT_MODE=strict
mixed() {
    ENABLE_RATE_LIMITS="$1" ENABLE_ROUTE_BATCHING="$2" ENABLE_SURGE_WAKEUPS="$3" \
        bash deploy/rehearse.sh load --mixed --support-burst
}
case "${1:-smoke}" in
    smoke)
        ENABLE_RATE_LIMITS=true bash deploy/rehearse.sh smoke
        ;;
    paced)
        for i in 1 2 3; do
            echo "Paced run $i of 3"
            bash deploy/rehearse.sh load
        done
        ;;
    submission)
        for count in 200 300; do
            ENABLE_JUDGING=true ENABLE_DEMO_STORE=true ENABLE_RATE_LIMITS=true \
                ENABLE_PICKUP_ETA=true ENABLE_HANDOFF_CODE=true ENABLE_FLEET_TRAFFIC=true \
                bash deploy/rehearse.sh load --orders "$count" --mixed --support-burst --slow-fleet
        done
        ;;
    traffic)
        FINAL_LOAD_ALL=true ENABLE_RATE_LIMITS=true ENABLE_ROUTE_BATCHING=true \
            ENABLE_SURGE_WAKEUPS=true ENABLE_PICKUP_ETA=true ENABLE_HANDOFF_CODE=true \
            ENABLE_FLEET_TRAFFIC=true bash deploy/rehearse.sh load --mixed --support-burst --slow-fleet
        ;;
    mixed)
        for i in 1 2 3; do
            echo "Control vs combined $i of 3"
            mixed false false false
            mixed true true true
        done
        mixed true false false
        mixed false true false
        mixed false false true
        ;;
    saturation)
        ENABLE_RATE_LIMITS=false ENABLE_ROUTE_BATCHING=false ENABLE_SURGE_WAKEUPS=false \
            bash deploy/rehearse.sh load --burst
        ENABLE_RATE_LIMITS=true bash deploy/rehearse.sh load --burst
        ;;
    quiet-idle) bash deploy/rehearse.sh quiet ;;
    quiet-polling) ENABLE_IDLE_WAKEUPS=false bash deploy/rehearse.sh quiet ;;
    *) echo "Unknown qualification profile" >&2; exit 1 ;;
esac
