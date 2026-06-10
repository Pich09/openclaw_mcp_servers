#!/bin/bash
# start_mcp_servers.sh
# Starts all 3 FastMCP servers in the background

echo "Starting MCP servers..."

python mcp_cust_billing_dbt.py &
PID1=$!
echo "  cust_billing started (PID $PID1) → http://localhost:7861/mcp"

python mcp_main_dbt.py &
PID2=$!
echo "  main_db      started (PID $PID2) → http://localhost:7862/mcp"

python mcp_ctlg_dbt.py &
PID3=$!
echo "  ctlg_db      started (PID $PID3) → http://localhost:7863/mcp"

python app.py &
PID4=$!
echo "  app          started (PID $PID4) → http://localhost:7860/mcp"

echo ""
echo "All servers running. PIDs: $PID1 $PID2 $PID3 $PID4"
echo "To stop all:  kill $PID1 $PID2 $PID3 $PID4"
echo ""
echo "Health checks:"
sleep 2
curl -s http://localhost:7861/health && echo " cust_billing OK" || echo " cust_billing FAILED"
curl -s http://localhost:7862/health && echo " main_db OK"      || echo " main_db FAILED"
curl -s http://localhost:7863/health && echo " ctlg_db OK"      || echo " ctlg_db FAILED"
curl -s http://localhost:7860/health && echo " app OK"          || echo " app FAILED"
wait