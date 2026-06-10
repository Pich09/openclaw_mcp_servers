#!/bin/bash
# start_auth_system.sh
# Starts all auth system services

set -e

# Load env
if [ -f .env ]; then
    export $(grep -v '^#' .env | xargs)
fi

echo "Starting OpenClaw Auth System..."

# 1. Start Registration API
echo "  → Registration API on port 8000"
nohup uvicorn registration_api:app --host 0.0.0.0 --port 8000 \
    > logs/api.log 2>&1 &
echo "    PID: $!"

sleep 1

# 2. Start Auth Gateway MCP server
echo "  → Auth Gateway MCP on port 7870"
nohup python mcp_auth_gateway.py \
    > logs/gateway.log 2>&1 &
echo "    PID: $!"

sleep 1

# 3. Start Streamlit admin UI
echo "  → Admin UI on port 8501"
nohup streamlit run admin_ui.py \
    --server.port 8501 \
    --server.address 0.0.0.0 \
    --server.headless true \
    > logs/ui.log 2>&1 &
echo "    PID: $!"

sleep 1

# 4. Start Telegram bot
echo "  → Telegram Bot"
nohup python telegram_bot.py \
    > logs/bot.log 2>&1 &
echo "    PID: $!"

echo ""
echo "All services started:"
echo "  Registration API : http://localhost:8000"
echo "  Admin UI         : http://localhost:8501"
echo "  Auth Gateway MCP : http://localhost:7870/mcp"
echo ""
echo "Logs: ./logs/"