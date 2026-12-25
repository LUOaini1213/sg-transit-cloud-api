#!/usr/bin/env bash
# One run in a real AWS account, from AWS CloudShell. See docs/REAL_AWS.md.
#
#   tools      put Terraform and the Python packages into this CloudShell
#   check      who, where, disk, quotas, what is already there       (free)
#   guard      an AWS Budgets budget that e-mails you                (free)
#   plan       what Terraform would create                           (free)
#   deploy     create it
#   load       ingest the recorded data and time it
#   test       integration tests and refusal checks against the real API
#   measure    latency, cold starts, alarms, traces, KMS use, metrics
#   analytics  the publishing workflow: SQL on the lake, counts compared, a planted fault
#   evidence   masked results in results/aws-<date>/                 (free)
#   destroy    delete everything, then look for leftovers
#   leftovers  what is still in the account                          (free)
#
# If CloudShell closes in the middle, run tools again and repeat the step: what
# exists is read from Terraform's state file.
#
# CloudShell uses the console sign-in, so no access key is created or stored.
# Whatever costs money or deletes says what it will do and waits for "yes".
set -euo pipefail
cd "$(dirname "$0")/.."

# Singapore, or Mumbai: an account made with the new AWS sign-up from Singapore can use Mumbai only.
# CloudShell sets AWS_REGION to the console's region and keeps a separate $HOME for each.
REGION=${AWS_REGION:-ap-southeast-1}
REGIONS="ap-southeast-1 ap-south-1"
PREFIX=sgtc-dev
BUDGET=sgtc-real-run-guard
TEST_QUEUE=itest-alarm-probe # made and deleted by the integration tests; Terraform does not know it
TERRAFORM_VERSION=1.15.9 # as in CI
# From https://releases.hashicorp.com/terraform/1.15.9/terraform_1.15.9_SHA256SUMS
TERRAFORM_SHA256=76edd0b22d2f27d3d2e097cd793209646f719cf60f02ff3af626b07361137da1

# $HOME in CloudShell keeps 1 GB between sessions; everything else is wiped.
# The repository, Terraform's state and the results stay in $HOME. The programs
# go to temporary space: the AWS provider alone takes 0.85 GB unpacked.
NEED_MB=1500
free_mb() { df -Pm "$1" | awk 'NR==2 {print $4}'; }
find_work() { # the folder in use, else the first place with room
  local d
  for d in /tmp /aws/mde /var/tmp; do if [ -d "$d/sgtc/bin" ]; then echo "$d/sgtc"; return; fi; done
  for d in /tmp /aws/mde /var/tmp; do
    if [ -w "$d" ] && [ "$(free_mb "$d")" -ge "$NEED_MB" ]; then echo "$d/sgtc"; return; fi
  done
  echo /tmp/sgtc
}
WORK=${SGTC_WORK:-$(find_work)}
export TF_DATA_DIR="$WORK/terraform-data" TMPDIR="$WORK/tmp" CHECKPOINT_DISABLE=1 TF_IN_AUTOMATION=1
export AWS_PAGER="" AWS_DEFAULT_REGION=$REGION TF_VAR_region=$REGION
export REAL_REPORTS="$PWD/reports/real"
STATE_COPY="$HOME/sgtc-state.tar.gz"
PATH="$WORK/bin:$PATH"
PY="$WORK/venv/bin/python"
[ -x "$PY" ] || PY=python3

die() { echo "STOP: $*" >&2; exit 1; }
say() { printf '%s\n' "$*"; }
next() { say ""; say "Done. Next: $0 $1"; } # the last line of every good step

confirm() { # confirm "what will happen": continues only on the exact word yes
  printf '\n%s\n' "$1"
  local answer=""
  read -r -p "Type yes to go on: " answer || true
  [ "$answer" = "yes" ] || { say "Nothing done."; exit 3; }
}

in_cloudshell() {
  [ "${AWS_EXECUTION_ENV:-}" = CloudShell ] || [ "$HOME" = /home/cloudshell-user ] || die "run this in AWS CloudShell, not on a computer with stored keys"
  [ -z "${AWS_ENDPOINT_URL:-}" ] || die "AWS_ENDPOINT_URL is set; that points at an emulator"
  [ -z "${AWS_ACCESS_KEY_ID:-}" ] || die "AWS_ACCESS_KEY_ID is set; CloudShell does not need an access key"
  case " $REGIONS " in *" ${AWS_REGION:-none} "*) ;; *) die "CloudShell is open in ${AWS_REGION:-an unknown region}; switch the console to Singapore (ap-southeast-1) or Mumbai (ap-south-1) and open it again" ;; esac
}

need_tools() {
  command -v terraform >/dev/null && [ -x "$WORK/venv/bin/python" ] ||
    die "run '$0 tools' first (also after CloudShell has closed a session: /tmp is wiped)"
}

look() { # STACK: up, half-deployed ... (scripts/real_state.py); COUNT: resources; MINUTES: since the first apply
  read -r STACK COUNT MINUTES < <(python3 scripts/real_state.py status) || die "cannot tell what is deployed; see the error above"
}

stack_line() {
  case "$STACK" in
    none) echo "Nothing is deployed; run '$0 deploy' first." ;;
    up) echo "The stack has been up for $MINUTES minutes. '$0 destroy' ends it." ;;
    half-deployed) echo "A deploy was interrupted. $COUNT resources exist and cost money. Run '$0 plan' and '$0 deploy' again, or '$0 destroy'." ;;
    half-destroyed) echo "A destroy was interrupted. $COUNT resources still exist and cost money. Run '$0 destroy' again." ;;
    cleanup) echo "Terraform has deleted its resources, but the last clean-up steps did not run. Run '$0 destroy' again." ;;
    state-lost) echo "A stack was deployed from here, but Terraform's state is gone, so the stack may still be up. See 'If Terraform's state is lost' in docs/REAL_AWS.md." ;;
    *) echo "infra/terraform.tfstate is damaged, so the stack may still be up. See 'If Terraform's state is lost' in docs/REAL_AWS.md." ;;
  esac
}

need_stack() { [ "$STACK" = up ] || die "$(stack_line)"; }

budget_set() { aws budgets describe-budget --account-id "$1" --budget-name "$BUDGET" --region us-east-1 >/dev/null 2>&1; }

cmd_tools() {
  local zip="terraform_${TERRAFORM_VERSION}_linux_amd64.zip" base="https://releases.hashicorp.com/terraform/$TERRAFORM_VERSION"
  local py="" v
  confirm "This downloads into $WORK (wiped when CloudShell closes the session):
  - $base/$zip, about 30 MB, from HashiCorp's release server.
    Its SHA-256 must equal the one written in this script and the one HashiCorp publishes.
  - boto3, pytest and requests from PyPI, at the versions in requirements.txt.
  - Python 3.12 from Amazon's own package repository, only if CloudShell has nothing newer than 3.9.
It costs nothing."
  mkdir -p "$WORK/download"
  (
    cd "$WORK/download"
    curl -sSfLO "$base/$zip"
    curl -sSfLO "$base/terraform_${TERRAFORM_VERSION}_SHA256SUMS"
    echo "$TERRAFORM_SHA256  $zip" | sha256sum -c - || die "checksum differs from the one in this script"
    grep " $zip\$" "terraform_${TERRAFORM_VERSION}_SHA256SUMS" | sha256sum -c - || die "checksum differs from HashiCorp's list"
    unzip -qo "$zip" terraform -d "$WORK/bin"
    rm -f "$zip"
  )
  for v in python3.14 python3.13 python3.12 python3.11 python3.10; do
    if command -v "$v" >/dev/null; then py=$v; break; fi
  done
  if [ -z "$py" ]; then sudo dnf install -y -q python3.12 python3.12-pip; py=python3.12; fi
  "$py" -m venv "$WORK/venv"
  grep -E '^(boto3|pytest|requests)==' requirements.txt > "$WORK/requirements.txt"
  "$WORK/venv/bin/pip" install -q --disable-pip-version-check -r "$WORK/requirements.txt"
  "$WORK/bin/terraform" version | head -1
  "$WORK/venv/bin/python" -c 'import sys, boto3; print("Python", sys.version.split()[0], "boto3", boto3.__version__)'
  next check
}

cmd_check() {
  local account arn kind aliases shown home_mb work_mb conc role plan existing bad=0
  account=$(aws sts get-caller-identity --query Account --output text)
  arn=$(aws sts get-caller-identity --query Arn --output text)
  case "$arn" in
    *:root) kind="the root user. It works, but AWS advises against it; an IAM user or Identity Center user with AdministratorAccess is safer" ;;
    *:user/*) kind="an IAM user" ;;
    *AWSReservedSSO_*) kind="an IAM Identity Center user" ;;
    *) kind="an assumed role" ;;
  esac
  aliases=$(aws iam list-account-aliases --query 'AccountAliases[0]' --output text 2>/dev/null || echo None)
  if [ "$aliases" = None ]; then shown="none"; else shown="${aliases:0:2}***"; fi
  mkdir -p "$REAL_REPORTS"
  # Only for masking later. reports/ is ignored by git.
  python3 - "$account" "$aliases" > "$REAL_REPORTS/identity.json" <<'PY'
import json, sys
print(json.dumps({"account": sys.argv[1], "aliases": [a for a in sys.argv[2:] if a != "None"]}))
PY
  say "Account      ********${account:8} (alias $shown), signed in as $kind"
  say "Region       $AWS_REGION"
  plan=$(aws freetier get-account-plan-state --region us-east-1 --query '[accountPlanType,accountPlanStatus]' --output text 2>/dev/null || echo "not available")
  say "Account plan $plan"

  home_mb=$(free_mb "$HOME"); work_mb=$(free_mb "$WORK")
  say "Disk         $home_mb MB free in \$HOME (need 100), $work_mb MB free in $WORK (need $NEED_MB before 'plan')"
  [ "$home_mb" -ge 100 ] || { say "  BAD: free some space in \$HOME"; bad=1; }
  [ "$work_mb" -ge "$NEED_MB" ] || [ -d "$TF_DATA_DIR/providers" ] || { say "  BAD: set SGTC_WORK to a folder with more space"; bad=1; }

  conc=$(aws lambda get-account-settings --query AccountLimit.ConcurrentExecutions --output text)
  say "Lambda       $conc concurrent executions allowed (need 10; the queue uses at most 5)"
  [ "$conc" -ge 10 ] || { say "  BAD: ask for more in Service Quotas, or lower process_max_concurrency in infra/real.tfvars"; bad=1; }

  role=$(aws apigateway get-account --query cloudwatchRoleArn --output text)
  case "$role" in
    None | "") say "API Gateway  no logging role set for this region yet" ;;
    *"/$PREFIX-apigw-logs") say "API Gateway  logging role is this project's own" ;;
    *) say "API Gateway  a logging role of something else is set; deploy replaces it and destroy puts it back" ;;
  esac

  if existing=$(aws dynamodb describe-table --table-name "$PREFIX-stops" --query Table.TableStatus --output text 2>/dev/null); then
    if [ "$COUNT" != 0 ]; then
      say "Stack        $COUNT resources, deployed by this copy"
    else
      say "Stack        BAD: $PREFIX-stops exists ($existing) but Terraform's state here does not know it. See 'If Terraform's state is lost' in docs/REAL_AWS.md"
      bad=1
    fi
  elif [ "$COUNT" = 0 ]; then
    say "Stack        nothing named $PREFIX-* yet"
  fi
  if budget_set "$account"; then
    say "Budget       $BUDGET is there"
  else
    say "Budget       not set yet; 'guard' sets it and 'deploy' wants it"
  fi
  [ "$bad" = 0 ] || die "see BAD above"
  case "$STACK" in
    none) say "All good."; next guard ;;
    up) say "All good."; say ""; say "Done. Go on where you stopped, or end it with '$0 destroy'." ;;
    *) say "The account is fine, but the stack is not:"; stack_line ;;
  esac
}

cmd_guard() {
  local account limit="" email="" budget subs
  account=$(aws sts get-caller-identity --query Account --output text)
  if [ "${1:-}" = remove ]; then
    confirm "This deletes the budget $BUDGET. No more e-mails from it."
    aws budgets delete-budget --account-id "$account" --budget-name "$BUDGET" --region us-east-1
    say "Deleted."
    return
  fi
  if budget_set "$account"; then
    say "$BUDGET already exists. '$0 guard remove' deletes it."
    next plan
    return
  fi
  say "The limit is for the whole account. A forgotten stack costs about US\$0.06 a day, so
only a low limit notices it. If this account already costs more than US\$1 a month,
take one dollar more than it usually costs."
  read -r -p "Monthly limit in US dollars [1]: " limit || true
  limit=${limit:-1}
  [[ "$limit" =~ ^[1-9][0-9]{0,2}$ ]] || die "the limit must be a whole number from 1 to 999"
  read -r -p "E-mail address for the warnings (sent to AWS Budgets, saved nowhere here): " email || true
  [[ "$email" =~ ^[^[:space:]\"\\@]+@[^[:space:]\"\\@]+\.[^[:space:]\"\\@]+$ ]] || die "that does not look like an e-mail address"
  confirm "This creates the budget $BUDGET: US\$$limit a month, all services of this account,
counted before credits and refunds, so that it also warns while credits pay the bill.
AWS e-mails you at 50 % and 100 % of the limit. It also e-mails when its forecast passes
the limit, but AWS needs about 5 weeks of use before it makes a forecast.
The budget only warns: it does not stop anything, and AWS promises new figures only once
a day. What ends the cost is '$0 destroy'. The budget itself is free."
  # By default credits are subtracted: an account that lives on credits would
  # show US$0 and never warn.
  budget="{\"BudgetName\":\"$BUDGET\",\"BudgetLimit\":{\"Amount\":\"$limit\",\"Unit\":\"USD\"},\"TimeUnit\":\"MONTHLY\",\"BudgetType\":\"COST\",\"CostTypes\":{\"IncludeCredit\":false,\"IncludeRefund\":false}}"
  subs="[{\"SubscriptionType\":\"EMAIL\",\"Address\":\"$email\"}]"
  aws budgets create-budget --region us-east-1 --account-id "$account" --budget "$budget" \
    --notifications-with-subscribers "[
      {\"Notification\":{\"NotificationType\":\"ACTUAL\",\"ComparisonOperator\":\"GREATER_THAN\",\"Threshold\":50,\"ThresholdType\":\"PERCENTAGE\"},\"Subscribers\":$subs},
      {\"Notification\":{\"NotificationType\":\"ACTUAL\",\"ComparisonOperator\":\"GREATER_THAN\",\"Threshold\":100,\"ThresholdType\":\"PERCENTAGE\"},\"Subscribers\":$subs},
      {\"Notification\":{\"NotificationType\":\"FORECASTED\",\"ComparisonOperator\":\"GREATER_THAN\",\"Threshold\":100,\"ThresholdType\":\"PERCENTAGE\"},\"Subscribers\":$subs}]"
  say "Budget set."
  next plan
}

tf() { terraform -chdir=infra "$@"; }

cmd_plan() {
  need_tools
  mkdir -p "$REAL_REPORTS"
  tf init -input=false -lockfile=readonly
  tf validate
  tf plan -input=false -parallelism=5 -var-file=real.tfvars -out="$WORK/tfplan"
  say "Nothing has been created. 'deploy' applies exactly this plan."
  next deploy
}

save_state() { # the way back if CloudShell's home folder is ever lost
  [ -f infra/terraform.tfstate ] || return 0
  (umask 077; tar czf "$STATE_COPY" infra/terraform.tfstate reports/real)
  say ""
  say "Take a copy of Terraform's state home now: Actions > Download file > $STATE_COPY
Without the state nothing here can delete the stack for you. The file holds your account
id, so do not publish it."
}

cmd_deploy() {
  local n old account status=0
  need_tools
  case "$STACK" in none | up | half-deployed) ;; *) die "$(stack_line)" ;; esac
  [ -f "$WORK/tfplan" ] || die "run '$0 plan' first"
  [ -f "$REAL_REPORTS/identity.json" ] || die "run '$0 check' first"
  account=$(aws sts get-caller-identity --query Account --output text)
  if ! budget_set "$account"; then
    [ "${1:-}" = without-budget ] ||
      die "there is no budget, so nothing would tell you about a forgotten stack. Run '$0 guard' first. Only if this account may not use AWS Budgets: '$0 deploy without-budget'"
    confirm "This deploys without a budget. Nothing will remind you of the stack, so you have to
run '$0 destroy' yourself."
  fi
  n=$(tf show -json "$WORK/tfplan" | "$PY" -c 'import json,sys; print(sum("create" in r["change"]["actions"] for r in json.load(sys.stdin).get("resource_changes", [])))')
  confirm "This creates $n resources in your account, in $REGION.
The whole run (deploy, load, test, measure, destroy) uses less than US\$0.50 at list price.
Left running and unused it costs about US\$0.06 a day. The API is public: if someone finds
the address and floods it, about US\$1.50 an hour, until you run '$0 destroy'.
See docs/REAL_AWS.md for the sums."
  if [ "$STACK" = none ] && { [ -f "$REAL_REPORTS/outputs-destroyed.json" ] || [ -f "$REAL_REPORTS/destroy.json" ]; }; then
    old="$REAL_REPORTS/../real-until-$(date +%Y%m%d-%H%M%S)" # results of an earlier run
    mkdir "$old"
    find "$REAL_REPORTS" -maxdepth 1 -type f ! -name identity.json -exec mv {} "$old/" \;
  fi
  # What the account looked like before, so that destroy can put it back.
  if [ ! -f "$REAL_REPORTS/before.json" ]; then
    aws logs describe-log-groups --log-group-name-prefix /aws/apigateway/welcome \
      --query 'length(logGroups)' --output text > "$REAL_REPORTS/before_welcome"
    aws apigateway get-account --query '{role: cloudwatchRoleArn}' --output json > "$REAL_REPORTS/before.tmp"
    mv "$REAL_REPORTS/before.tmp" "$REAL_REPORTS/before.json"
  fi
  # outputs.json stands for a complete deploy, so it must not outlive a new
  # apply. The masking still needs the old values.
  if [ -f "$REAL_REPORTS/outputs.json" ]; then mv "$REAL_REPORTS/outputs.json" "$REAL_REPORTS/outputs-earlier.json"; fi
  python3 scripts/real_state.py begin apply
  tf apply -input=false -parallelism=5 "$WORK/tfplan" || status=$?
  python3 scripts/real_state.py end apply "$status"
  rm -f "$WORK/tfplan"
  if [ "$status" != 0 ]; then
    save_state
    look
    die "apply failed; read the error above. $(stack_line)"
  fi
  tf output -json > "$REAL_REPORTS/outputs.tmp"
  mv "$REAL_REPORTS/outputs.tmp" "$REAL_REPORTS/outputs.json"
  save_state
  next load
}

cmd_load() {
  need_tools; need_stack
  confirm "This sends the 47,995 recorded records through the pipeline: about 52,000 DynamoDB
write units and 100 Lambda pages, about US\$0.04. Takes a few minutes."
  "$PY" scripts/real_measure.py load || die "the load failed; see above. The stack is still up. Keep the text, then run '$0 load' again or stop with '$0 destroy'"
  say ""
  say "Optional: measure the API from your own computer too, now that it has data. That takes
about 4 minutes and needs no AWS sign-in. Not while 'measure' runs here: the API lets
only 10 requests a second through for each route.
  python scripts/bench_api.py $(tf output -raw invoke_url) 200 latency-laptop.json 0.125"
  next test
}

cmd_test() {
  local bad=0
  need_tools; need_stack
  grep -qs '"runs"' "$REAL_REPORTS/load.json" || die "no finished load; run '$0 load' first"
  confirm "This runs the integration tests and the refusal checks against the real API. It
ingests one snapshot again and sends one page that cannot be processed, about US\$0.01.
Takes 10 to 25 minutes, mostly waiting for that page to reach the DLQ and for the alarm.
CloudShell closes after 20 to 30 minutes without a key press: press Enter now and then."
  # A test run that was cut off leaves its bad page in the queue or in the DLQ.
  "$PY" scripts/real_measure.py reset || die "the queues are not ready for the tests; see above. The stack is still up. '$0 destroy' ends it"
  STACK_TARGET=aws STACK_OUTPUTS="$REAL_REPORTS/outputs.json" LOAD_REPORT="$REAL_REPORTS/load.json" \
    TEST_REPORT="$REAL_REPORTS/integration.json" "$PY" -m pytest tests/integration -rA -s || bad=1
  "$PY" scripts/check_iam.py "$REAL_REPORTS/outputs.json" || bad=1
  "$PY" scripts/real_checks.py || bad=1
  [ "$bad" = 0 ] || die "something failed; see above. The stack is still up. Keep the text, then go on with '$0 measure', run '$0 test' again, or stop with '$0 destroy'"
  next measure
}

cmd_measure() {
  need_tools; need_stack
  [ $# -gt 0 ] || set -- latency cold traces alarms metrics kms
  confirm "This measures: $*. About 1,300 API requests, 10 short changes to the API function's
description to force cold starts, and a lowered alarm threshold for a few minutes, all put
back afterwards. About US\$0.02. The alarms take 10 to 25 minutes: press Enter now and then."
  "$PY" scripts/real_measure.py "$@" ||
    die "a measurement failed; see above. The stack is still up. Repeat only that one, for example '$0 measure alarms', or stop with '$0 destroy'"
  next analytics
}

cmd_analytics() {
  need_tools; need_stack
  grep -qs '"runs"' "$REAL_REPORTS/load.json" || die "no finished load; run '$0 load' first"
  confirm "This runs the publishing workflow four times, once with a planted fault: about 130,000
DynamoDB write units and 30 small Athena queries, about US\$0.10. Takes 5 to 15 minutes."
  "$PY" scripts/real_analytics.py ||
    die "something failed; see above. The stack is still up. Repeat with '$0 analytics', or stop with '$0 destroy'"
  next destroy
}

cmd_evidence() {
  local dir
  "$PY" scripts/real_evidence.py "$@"
  for dir in results/aws-*; do :; done # the last one is the newest
  tar czf "$HOME/sgtc-evidence.tar.gz" "$dir"
  say "To take it home: Actions > Download file > $HOME/sgtc-evidence.tar.gz"
}

drop_test_queue() { # a test run that was cut off leaves it behind
  local url
  url=$(aws sqs get-queue-url --queue-name "$TEST_QUEUE" --query QueueUrl --output text 2>/dev/null) || return 0
  [ -n "$url" ] || return 0
  aws sqs delete-queue --queue-url "$url"
  say "Deleted $TEST_QUEUE, the queue of a test run that was cut off."
}

destroy_stack() {
  local t try status=0
  # Deleting a table while point-in-time recovery is on leaves a backup for 35 days.
  for t in stops speeds meta; do
    aws dynamodb update-continuous-backups --table-name "$PREFIX-$t" \
      --point-in-time-recovery-specification PointInTimeRecoveryEnabled=false >/dev/null 2>&1 || true
  done
  python3 scripts/real_state.py begin destroy
  # S3 may still deliver an access log into a bucket that has just been emptied.
  for try in 1 2 3; do
    status=0
    tf destroy -auto-approve -input=false -parallelism=5 -var-file=real.tfvars || status=$?
    [ "$status" != 0 ] || break
    say "Attempt $try failed; trying again in 30 s."
    sleep 30
  done
  python3 scripts/real_state.py end destroy "$status"
  [ "$status" = 0 ] || die "destroy failed three times. Run it again; '$0 leftovers' shows what is still there"
}

finish_destroy() { # what Terraform does not do; every step may run twice
  local role
  if [ -f "$REAL_REPORTS/before.json" ]; then
    role=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["role"] or "")' "$REAL_REPORTS/before.json")
    if [ -n "$role" ]; then
      aws apigateway update-account --patch-operations "op=replace,path=/cloudwatchRoleArn,value=$role" >/dev/null
      say "API Gateway's earlier logging role is back."
    fi
    if [ "$(cat "$REAL_REPORTS/before_welcome")" = 0 ]; then
      aws logs delete-log-group --log-group-name /aws/apigateway/welcome 2>/dev/null || true
    fi
  fi
  python3 scripts/real_state.py forget # keeps the measurements for 'evidence'
}

cmd_destroy() {
  need_tools
  if [ "$STACK" = unreadable ] || { [ "$STACK" = state-lost ] && [ -f "$STATE_COPY" ]; }; then die "$(stack_line)"; fi
  [ -d "$TF_DATA_DIR/providers" ] || tf init -input=false -lockfile=readonly
  if [ "$COUNT" != 0 ]; then
    confirm "This deletes all $COUNT resources of the stack with everything in them: buckets, tables,
queues, logs. It cannot be undone. The recorded data stays in the repository.
The KMS key is scheduled for deletion and AWS removes it after 7 days."
    drop_test_queue
    destroy_stack
  else
    [ "$STACK" != state-lost ] || say "If you downloaded sgtc-state.tar.gz after the deploy, answer no and put it back first."
    confirm "This finds no resources in Terraform's state, so it only finishes the clean-up: it puts
back API Gateway's earlier logging role if there was one, deletes the queue
$TEST_QUEUE and the log group /aws/apigateway/welcome if this run left them,
and lists what is still in the account."
    drop_test_queue
  fi
  finish_destroy
  cmd_leftovers
  say "The cost has ended."
  next evidence
}

cmd_leftovers() {
  need_tools
  look
  if [ "$COUNT" = 0 ] || [ "$STACK" = unreadable ]; then
    "$PY" scripts/real_leftovers.py --prefix "$PREFIX" --by-hand ||
      die "something is left. AWS can go on listing deleted things for some minutes, so run '$0 leftovers' again in 5 minutes. What is still listed then has to be deleted by hand, in the order above"
  else
    "$PY" scripts/real_leftovers.py --prefix "$PREFIX" || die "Terraform knows $COUNT resources; '$0 destroy' deletes them"
  fi
}

usage() { sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }

cmd=${1:-}
[ $# -eq 0 ] || shift
case "$cmd" in
  tools | check | guard | plan | deploy | load | test | measure | analytics | evidence | destroy | leftovers)
    in_cloudshell
    mkdir -p "$WORK/bin" "$TMPDIR"
    look
    [ "$STACK" = none ] || stack_line
    "cmd_$cmd" "$@" ;;
  *) usage ;;
esac
