#!/bin/bash
# Start the SetuHaul live agent control room service
set -e

cd "$(dirname "$0")"

# Activate venv
if [ -f .venv/bin/activate ]; then
  source .venv/bin/activate
fi

# Kill any existing service on port 8080
pkill -f "yard_operations_service" 2>/dev/null || true
sleep 1

# Start the service
echo "=== Starting SetuHaul Live Agent Control Room ==="
echo "Dashboard: http://127.0.0.1:8080/dashboard"
echo "SSE Stream: http://127.0.0.1:8080/stream"
echo "Health: http://127.0.0.1:8080/health"
echo ""
python3 -m api.yard_operations_service --port 8080 --db db/setuhaul_freight_operations.db
