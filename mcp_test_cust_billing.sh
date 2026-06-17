#!/bin/bash

BASE_URL="http://localhost:7861/mcp"
TEST_ACC=102872588

echo "🔍 Listing tools..."
mcporter list-tools $BASE_URL

echo "=============================="
echo "🧪 Running tool tests..."
echo "=============================="

# -------------------------
# CUSTOMER
# -------------------------
echo "Testing customer-related tools..."

echo "Testing get_customer..."
mcporter call --http-url $BASE_URL --allow-http get_customer account_no_masked="$TEST_ACC"

echo "Testing get_customer_count..."
mcporter call --http-url $BASE_URL --allow-http get_customer_count collection_indicator=1

echo "Testing get_customers..."
mcporter call --http-url $BASE_URL --allow-http get_customers limit=5

echo "Testing get_customer_summary..."
mcporter call --http-url $BASE_URL --allow-http get_customer_summary account_no_masked="$TEST_ACC"

# -------------------------
# COLLECTIONS
# -------------------------
echo "Testing collections-related tools..."

echo "Testing get_collections..."
mcporter call --http-url $BASE_URL --allow-http get_collections account_no_masked="$TEST_ACC"

echo "Testing get_collections_summary..."
mcporter call --http-url $BASE_URL --allow-http get_collections_summary

# -------------------------
# INVOICES / REVENUE
# -------------------------
echo "Testing invoice and revenue-related tools..."

echo "Testing get_invoices..."
mcporter call --http-url $BASE_URL --allow-http get_invoices account_no_masked="$TEST_ACC"

echo "Testing get_revenue_summary..."
mcporter call --http-url $BASE_URL --allow-http get_revenue_summary

echo "Testing revenue trends..."
mcporter call --http-url $BASE_URL --allow-http get_revenue_trend months=3

echo "Testing postpaid revenue trends..."
mcporter call --http-url $BASE_URL --allow-http get_postpaid_revenue_trend months=3

echo "Testing prepaid revenue trends..."
mcporter call --http-url $BASE_URL --allow-http get_prepaid_revenue_trend months=3

echo "Testing ARPU by segment..."
mcporter call --http-url $BASE_URL --allow-http get_arpu_by_segment months=3

echo "Testing revenue by account type..."
mcporter call --http-url $BASE_URL --allow-http get_revenue_by_account_type

# -------------------------
# PAYMENTS / PREPAID
# -------------------------
echo "Testing payments and prepaid-related tools..."

echo "Testing get_payments..."
mcporter call --http-url $BASE_URL --allow-http get_payments account_no_masked="$TEST_ACC"

echo "Testing get_payment_summary..."
mcporter call --http-url $BASE_URL --allow-http get_recharge account_no_masked="$TEST_ACC"

echo "Testing get_recharge_summary..."
mcporter call --http-url $BASE_URL --allow-http get_recharge_summary

# -------------------------
# OFFERS
# -------------------------
echo "Testing offer-related tools..."

echo "Testing get_offer_charges..."
mcporter call --http-url $BASE_URL --allow-http get_offer_charges account_no_masked="$TEST_ACC"

echo "Testing get_offer_charge_summary..."
mcporter call --http-url $BASE_URL --allow-http get_offer_charge_summary

echo "Testing get_subscribers_per_offer..."
mcporter call --http-url $BASE_URL --allow-http get_subscribers_per_offer

# -------------------------
# USAGE (CDR)
# -------------------------
echo "Testing usage and CDR-related tools..."

echo "Testing get_cdr..."
mcporter call --http-url $BASE_URL --allow-http get_cdr account_no_masked="$TEST_ACC" limit=5

echo "Testing get_cdr_summary..."
mcporter call --http-url $BASE_URL --allow-http get_cdr_summary

# -------------------------
# ADVANCED / DIAGNOSTICS
# -------------------------
echo "Testing advanced diagnostic tools..."

echo "Testing diagnose_customer..."
mcporter call --http-url $BASE_URL --allow-http diagnose_customer account_no_masked="$TEST_ACC"

echo "Testing service_diagnostic_report..."
mcporter call --http-url $BASE_URL --allow-http get_payment_behavior account_no_masked="$TEST_ACC"

echo "Testing payment_behavior..."
mcporter call --http-url $BASE_URL --allow-http get_customer_revenue_trend account_no_masked="$TEST_ACC" months=3

echo "Testing customer_revenue_trend..."
mcporter call --http-url $BASE_URL --allow-http get_customer_lifetime_value account_no_masked="$TEST_ACC"

echo "Testing customer_lifetime_value..."
mcporter call --http-url $BASE_URL --allow-http get_dissatisfaction_signals account_no_masked="$TEST_ACC"

echo "Testing dissatisfaction_signals..."
mcporter call --http-url $BASE_URL --allow-http get_offer_subscriptions account_no_masked="$TEST_ACC"

echo "Testing offer_subscriptions..."
mcporter call --http-url $BASE_URL --allow-http get_cdr_usage_trend account_no_masked="$TEST_ACC" months=3

echo "Testing cdr_usage_trend..."
mcporter call --http-url $BASE_URL --allow-http get_revenue_by_product_trend months=3

# -------------------------
# CHURN (NEW ML TOOLS)
# -------------------------
echo "Testing churn-related tools..."

echo "Testing get_churn_summary..."
mcporter call --http-url $BASE_URL --allow-http get_churn_summary

echo "Testing get_churn_rate_by_month..."
mcporter call --http-url $BASE_URL --allow-http get_churn_rate_by_month months=6

echo "Testing get_high_risk_churners..."
mcporter call --http-url $BASE_URL --allow-http get_high_risk_churners limit=10 min_proba=0.7

echo "Testing get_churn_by_tenure_segment..."
mcporter call --http-url $BASE_URL --allow-http get_churn_by_tenure_segment

echo "Testing get_churn_revenue_impact..."
mcporter call --http-url $BASE_URL --allow-http get_churn_revenue_impact

echo "Testing get_churn_reason_analysis..."
mcporter call --http-url $BASE_URL --allow-http get_account_churn_prediction account_no_masked="$TEST_ACC"

# -------------------------
# SQL (SAFE TEST)
# -------------------------
echo "Testing execute_sql (safe test)..."
mcporter call --http-url $BASE_URL --allow-http execute_sql sql="SELECT COUNT(*) FROM MCP_CUSTOMER;" role="admin"

echo "=============================="
echo "✅ All tests executed"
echo "=============================="