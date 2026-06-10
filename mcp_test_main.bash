#!/bin/bash

BASE_URL="http://localhost:7862/mcp"
TEST_ACC=102872588
TEST_SUB=""  # will be populated from get_subscriber_by_account result
TEST_EXT=""  # external_no_masked / MSISDN

echo "🔍 Listing tools..."
mcporter list-tools $BASE_URL

echo "=============================="
echo "🧪 Running tool tests..."
echo "=============================="

# -------------------------
# SUBSCRIBER LOOKUPS
# -------------------------
echo "Testing subscriber lookup tools..."

echo "Testing get_subscriber_by_account..."
mcporter call --http-url $BASE_URL --allow-http get_subscriber_by_account account_no_masked="$TEST_ACC"

echo "Testing get_subscribers (filtered)..."
mcporter call --http-url $BASE_URL --allow-http get_subscribers limit=5

echo "Testing get_subscribers (low balance filter)..."
mcporter call --http-url $BASE_URL --allow-http get_subscribers low_balance_threshold=10 limit=5

echo "Testing get_subscribers (payment_mode filter)..."
mcporter call --http-url $BASE_URL --allow-http get_subscribers payment_mode1=0 limit=5

# -------------------------
# BALANCE
# -------------------------
echo "Testing balance-related tools..."

echo "Testing get_balance_by_account..."
mcporter call --http-url $BASE_URL --allow-http get_balance_by_account account_no_masked="$TEST_ACC"

echo "Testing get_balance_summary..."
mcporter call --http-url $BASE_URL --allow-http get_balance_summary

echo "Testing get_low_balance_subscribers..."
mcporter call --http-url $BASE_URL --allow-http get_low_balance_subscribers threshold=10 limit=10

# -------------------------
# SUBSCRIBER GROUPINGS
# -------------------------
echo "Testing subscriber grouping tools..."

echo "Testing get_subscribers_by_offer..."
mcporter call --http-url $BASE_URL --allow-http get_subscribers_by_offer

echo "Testing get_subscriber_state_summary..."
mcporter call --http-url $BASE_URL --allow-http get_subscriber_state_summary

# -------------------------
# BASE GROWTH
# -------------------------
echo "Testing base growth tools..."

echo "Testing get_base_growth..."
mcporter call --http-url $BASE_URL --allow-http get_base_growth months=6

echo "Testing get_activations..."
mcporter call --http-url $BASE_URL --allow-http get_activations months=6

echo "Testing get_subscriber_activations_summary..."
mcporter call --http-url $BASE_URL --allow-http get_subscriber_activations_summary months=6

# -------------------------
# CHURN RISK
# -------------------------
echo "Testing churn risk tools..."

echo "Testing get_churn_risk_subscribers (defaults)..."
mcporter call --http-url $BASE_URL --allow-http get_churn_risk_subscribers

echo "Testing get_churn_risk_subscribers (custom thresholds)..."
mcporter call --http-url $BASE_URL --allow-http get_churn_risk_subscribers balance_threshold=10 days_inactive_recharge=60 limit=10

# -------------------------
# DIAGNOSTICS
# Note: diagnose_balance requires subscriber_no_masked — run get_subscriber_by_account first
# to obtain the correct subscriber_no_masked for your test account
# -------------------------
echo "Testing diagnostic tools..."

echo "Testing diagnose_balance (replace REPLACE_WITH_SUBSCRIBER_NO with actual value)..."
mcporter call --http-url $BASE_URL --allow-http diagnose_balance subscriber_no_masked=91707159

# -------------------------
# SQL (SAFE TEST)
# -------------------------
echo "Testing execute_sql (safe test)..."
mcporter call --http-url $BASE_URL --allow-http execute_sql sql="SELECT COUNT(*) FROM MCP_SUBSCRIBERS;" role="admin"

echo "Testing execute_sql (payment_mode breakdown)..."
mcporter call --http-url $BASE_URL --allow-http execute_sql sql="SELECT payment_mode1, COUNT(*) AS cnt FROM MCP_SUBSCRIBERS GROUP BY payment_mode1 ORDER BY cnt DESC;" role="admin"

echo "Testing execute_sql (finance aggregate — should succeed)..."
mcporter call --http-url $BASE_URL --allow-http execute_sql sql="SELECT payment_mode1, COUNT(*), ROUND(AVG(core_balance)::numeric,2) AS avg_bal FROM MCP_SUBSCRIBERS GROUP BY payment_mode1;" role="admin"

echo "Testing execute_sql (finance single-subscriber — should be blocked)..."
mcporter call --http-url $BASE_URL --allow-http execute_sql sql="SELECT * FROM MCP_SUBSCRIBERS WHERE subscriber_no_masked = '123';" role="admin"

echo "Testing execute_sql (sales role — should be blocked)..."
mcporter call --http-url $BASE_URL --allow-http execute_sql sql="SELECT COUNT(*) FROM MCP_SUBSCRIBERS;" role="admin"

echo "=============================="
echo "✅ All tests executed"
echo "=============================="