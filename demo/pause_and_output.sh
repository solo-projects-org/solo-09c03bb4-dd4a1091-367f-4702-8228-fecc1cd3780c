#!/usr/bin/env sh
# Demo: producing trials and paused trials, with the actual-work headers.
# Start the service first:  docker compose up --build -d
# Then:                     BASE=http://127.0.0.1:8000 sh demo/pause_and_output.sh
#
# Work headers on POST /trials:
#   X-LP-Calls       linear programs actually solved for this request
#   X-Rebuilt-Groups groups whose exact replayable rate set was rebuilt
#
# A paused trial solves at most one LP per involved, CNY-anchored group (the
# feasibility/minimum direction) and rebuilds no rate set; a producing trial
# solves at most two LPs per group and rebuilds both net-value ends.
# Every trial reads the month's quotes once, so a correction/revert committed
# afterwards is only seen by the *next* trial.
set -eu
BASE="${BASE:-http://127.0.0.1:8000}"
MONTH="2026-07"

post_quote() { # ticket base quote min max
  curl -sS -X POST "$BASE/quotes" -H 'Content-Type: application/json' -d "{
    \"month\": \"$MONTH\", \"ticket_no\": \"$1\", \"base_ccy\": \"$2\",
    \"quote_ccy\": \"$3\", \"rate_min\": \"$4\", \"rate_max\": \"$5\"}" >/dev/null
  echo "  quote $1: $2/$3 [$4, $5]"
}

trial_headers() { # description balances-json
  echo "--- $1"
  curl -sS -D /tmp/pause_demo_headers -o /tmp/pause_demo_body \
    -X POST "$BASE/trials" -H 'Content-Type: application/json' \
    -d "{\"month\": \"$MONTH\", \"balances\": $2}"
  sed -n '1p;/^x-/Ip' /tmp/pause_demo_headers | tr -d '\r'
  python3 - <<'PY'
import json
body = json.load(open("/tmp/pause_demo_body"))
if "error" in body:
    err = body["error"]
    print("  blocked:", [r["code"] + "@" + str(r["group"]) for r in err["reasons"]])
    print("  usable:", [g["id"] for g in err["solved_groups"]], "quotes_read:", err["quotes_read"])
else:
    print("  min:", body["minimum"]["cny_net"], "max:", body["maximum"]["cny_net"],
          "quotes_read:", body["quotes_read"],
          "quote_checks:", [q["satisfied"] for q in body["minimum"]["quote_checks"]])
PY
}

echo "=== 0. health"
curl -sS "$BASE/health"; echo

echo "=== 1. seed: USD and EUR each reach CNY (separate groups); CHF/SGD never reach CNY"
post_quote Q-USD-001 USD CNY 6.90 7.10
post_quote Q-EUR-001 EUR CNY 7.60 7.90
post_quote Q-CHF-001 CHF SGD 1.40 1.50
post_quote Q-SGD-001 SGD CHF 0.66 0.71

echo
echo "=== 2. PRODUCING trial (USD + EUR): 200, min/max and both replayable rate sets"
echo "    expect X-LP-Calls: 4 (2 groups x 2 directions), X-Rebuilt-Groups: 2"
trial_headers "USD + EUR" '[{"currency":"USD","amount":"1000000"},{"currency":"EUR","amount":"-400000"}]'

echo
echo "=== 3. make EUR contradictory (Q-EUR-002 disjoint from Q-EUR-001), trial USD + EUR"
echo "    expect 409, X-LP-Calls: 2 (one feasibility LP each), X-Rebuilt-Groups: 0,"
echo "    USD still listed as usable, EUR reported as contradictory"
post_quote Q-EUR-002 EUR CNY 9.00 10.00
trial_headers "USD + EUR (EUR contradictory)" '[{"currency":"USD","amount":"1"},{"currency":"EUR","amount":"1"}]'

echo
echo "=== 4. PAUSED for a second reason: CHF/SGD have no CNY chain"
echo "    expect 409 with BOTH reason codes, X-LP-Calls: 1 (USD only; CHF/SGD spend none),"
echo "    X-Rebuilt-Groups: 0"
trial_headers "CHF + USD" '[{"currency":"CHF","amount":"1"},{"currency":"USD","amount":"1"}]'

echo
echo "=== 5. correct Q-EUR-002 into EUR's interval; the NEXT trial produces again"
echo "    expect 200, X-LP-Calls: 4, X-Rebuilt-Groups: 2 (the paused trial did not see the PUT)"
curl -sS -X PUT "$BASE/quotes/$MONTH/Q-EUR-002" -H 'Content-Type: application/json' -d "{
  \"base_ccy\": \"EUR\", \"quote_ccy\": \"CNY\", \"rate_min\": \"7.65\", \"rate_max\": \"7.85\"}" >/dev/null
echo "  PUT Q-EUR-002 -> EUR/CNY [7.65, 7.85]"
trial_headers "USD + EUR after correction" '[{"currency":"USD","amount":"1000000"},{"currency":"EUR","amount":"-400000"}]'

echo
echo "=== 6. revert the correction: EUR contradicts again, the next trial pauses"
echo "    expect 409, X-LP-Calls: 2, X-Rebuilt-Groups: 0"
curl -sS -X POST "$BASE/quotes/$MONTH/Q-EUR-002/revert" >/dev/null
echo "  POST revert Q-EUR-002"
trial_headers "USD + EUR after revert" '[{"currency":"USD","amount":"1"},{"currency":"EUR","amount":"1"}]'
