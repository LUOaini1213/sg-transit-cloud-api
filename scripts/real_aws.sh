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
#   evidence   masked results in results/aws-<date>/                 (free)
#   destroy    delete everything, then look for leftovers
#   leftovers  what is still in the account                          (free)
#
# CloudShell uses the console sign-in, so no access key is created or stored.
# Whatever costs money or deletes says what it will do and waits for "yes".
set -euo pipefail
cd "$(dirname "$0")/.."

REGION=ap-southeast-1
PREFIX=sgtc-dev
BUDGET=sgtc-real-run-guard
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
export AWS_PAGER="" AWS_DEFAULT_REGION=$REGION
export REAL_REPORTS="$PWD/reports/real"
PATH="$WORK/bin:$PATH"
PY="$WORK/venv/bin/python"
[ -x "$PY" ] || PY=python3

die() { echo "STOP: $*" >&2; exit 1; }
say() { printf '%s\n' "$*"; }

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
  [ "${AWS_REGION:-}" = "$REGION" ] || die "CloudShell is open in ${AWS_REGION:-an unknown region}; switch the console to Singapore ($REGION) and open it again"
}

need_tools() {
  command -v terraform >/dev/null && [ -x "$WORK/venv/bin/python" ] ||
    die "run '$0 tools' first (also after CloudShell has closed a session: /tmp is wiped)"
}

deployed() { [ -f "$REAL_REPORTS/outputs.json" ]; }
need_stack() { deployed || die "nothing deployed; run '$0 deploy' first"; }

uptime_line() {
  if deployed && [ -f "$REAL_REPORTS/deployed_at" ]; then
    say "The stack has been up for $((($(date +%s) - $(cat "$REAL_REPORTS/deployed_at")) / 60)) minutes. '$0 destroy' ends it."
  fi
}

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
    if deployed; then say "Stack        deployed by this copy"
    else say "Stack        BAD: $PREFIX-stops exists ($existing) but this copy did not deploy it"; bad=1; fi
  else
    say "Stack        nothing named $PREFIX-* yet"
  fi
  if aws budgets describe-budget --account-id "$account" --budget-name "$BUDGET" --region us-east-1 >/dev/null 2>&1; then
    say "Budget       $BUDGET is there"
  else
    say "Budget       not set; run '$0 guard'"
  fi
  [ "$bad" = 0 ] || die "see BAD above"
  say "All good."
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
  if aws budgets describe-budget --account-id "$account" --budget-name "$BUDGET" --region us-east-1 >/dev/null 2>&1; then
    say "$BUDGET already exists. '$0 guard remove' deletes it."
    return
  fi
  read -r -p "Monthly limit in US dollars for the whole account [5]: " limit || true
  limit=${limit:-5}
  [[ "$limit" =~ ^[1-9][0-9]{0,2}$ ]] || die "the limit must be a whole number from 1 to 999"
  read -r -p "E-mail address for the warnings (sent to AWS Budgets, saved nowhere here): " email || true
  [[ "$email" =~ ^[^[:space:]\"\\@]+@[^[:space:]\"\\@]+\.[^[:space:]\"\\@]+$ ]] || die "that does not look like an e-mail address"
  confirm "This creates the budget $BUDGET: US\$$limit a month, all services of this account.
AWS e-mails you at 50 % and 100 % of the limit, and when the forecast passes it.
It only warns: it does not stop anything, and AWS promises new figures only once a
day. What ends the cost is '$0 destroy'. The budget itself is free."
  budget="{\"BudgetName\":\"$BUDGET\",\"BudgetLimit\":{\"Amount\":\"$limit\",\"Unit\":\"USD\"},\"TimeUnit\":\"MONTHLY\",\"BudgetType\":\"COST\"}"
  subs="[{\"SubscriptionType\":\"EMAIL\",\"Address\":\"$email\"}]"
  aws budgets create-budget --region us-east-1 --account-id "$account" --budget "$budget" \
    --notifications-with-subscribers "[
      {\"Notification\":{\"NotificationType\":\"ACTUAL\",\"ComparisonOperator\":\"GREATER_THAN\",\"Threshold\":50,\"ThresholdType\":\"PERCENTAGE\"},\"Subscribers\":$subs},
      {\"Notification\":{\"NotificationType\":\"ACTUAL\",\"ComparisonOperator\":\"GREATER_THAN\",\"Threshold\":100,\"ThresholdType\":\"PERCENTAGE\"},\"Subscribers\":$subs},
      {\"Notification\":{\"NotificationType\":\"FORECASTED\",\"ComparisonOperator\":\"GREATER_THAN\",\"Threshold\":100,\"ThresholdType\":\"PERCENTAGE\"},\"Subscribers\":$subs}]"
  say "Budget set."
}

tf() { terraform -chdir=infra "$@"; }
resources() { tf state list 2>/dev/null | grep -vc '^data\.' || true; } # how many Terraform knows of

cmd_plan() {
  need_tools
  mkdir -p "$REAL_REPORTS"
  tf init -input=false -lockfile=readonly
  tf validate
  tf plan -input=false -parallelism=5 -var-file=real.tfvars -out="$WORK/tfplan"
  say "Nothing has been created. '$0 deploy' applies exactly this plan."
}

cmd_deploy() {
  local n t0 old status=0
  need_tools
  [ -f "$WORK/tfplan" ] || die "run '$0 plan' first"
  [ -f "$REAL_REPORTS/identity.json" ] || die "run '$0 check' first"
  n=$(tf show -json "$WORK/tfplan" | "$PY" -c 'import json,sys; print(sum("create" in r["change"]["actions"] for r in json.load(sys.stdin).get("resource_changes", [])))')
  confirm "This creates $n resources in your account, in $REGION.
The whole run (deploy, load, test, measure, destroy) uses less than US\$0.50 at list price.
Left running and unused it costs about US\$0.06 a day. See docs/REAL_AWS.md for the sums."
  if [ -f "$REAL_REPORTS/outputs-destroyed.json" ]; then # results of an earlier run
    old="$REAL_REPORTS/../real-until-$(date +%Y%m%d-%H%M%S)"
    mkdir "$old"
    find "$REAL_REPORTS" -maxdepth 1 -type f ! -name identity.json -exec mv {} "$old/" \;
  fi
  # What the account looked like before, so that destroy can put it back.
  if [ ! -f "$REAL_REPORTS/before.json" ]; then
    aws apigateway get-account --query '{role: cloudwatchRoleArn}' --output json > "$REAL_REPORTS/before.json"
    aws logs describe-log-groups --log-group-name-prefix /aws/apigateway/welcome \
      --query 'length(logGroups)' --output text > "$REAL_REPORTS/before_welcome"
  fi
  date +%s > "$REAL_REPORTS/deployed_at"
  t0=$SECONDS
  tf apply -input=false -parallelism=5 "$WORK/tfplan" || status=$?
  rm -f "$WORK/tfplan"
  tf output -json > "$REAL_REPORTS/outputs.json"
  [ "$status" = 0 ] || die "apply failed part way. Some resources exist now: read the error above, then run '$0 plan' and '$0 deploy' again, or '$0 destroy'"
  printf '{"resources_added": %s, "seconds": %s, "started_at": "%s"}\n' "$(resources)" "$((SECONDS - t0))" \
    "$(date -u -d "@$(cat "$REAL_REPORTS/deployed_at")" +%Y-%m-%dT%H:%M:%S+00:00)" > "$REAL_REPORTS/deploy.json"
  say ""
  say "API address, for a latency run from your own computer in Singapore:"
  say "  python scripts/bench_api.py $(tf output -raw invoke_url) 200 latency-laptop.json"
}

cmd_load() {
  need_tools; need_stack
  confirm "This sends the 47,995 recorded records through the pipeline: about 52,000 DynamoDB
write units and 100 Lambda pages, about US\$0.04. Takes a few minutes."
  "$PY" scripts/real_measure.py load
}

cmd_test() {
  local bad=0
  need_tools; need_stack
  grep -qs '"runs"' "$REAL_REPORTS/load.json" || die "no finished load; run '$0 load' first"
  confirm "This runs the integration tests and the refusal checks against the real API. It
ingests one snapshot again and sends one page that cannot be processed, about US\$0.01.
Takes 10 to 25 minutes, mostly waiting for that page to reach the DLQ and for the alarm.
CloudShell closes after 20 to 30 minutes without a key press: press Enter now and then."
  if [ -f "$REAL_REPORTS/integration.json" ]; then
    # the bad page of the last test run
    aws sqs purge-queue --queue-url "$(aws sqs get-queue-url --queue-name "$PREFIX-pages-dlq" --query QueueUrl --output text)"
    sleep 60
  fi
  STACK_TARGET=aws STACK_OUTPUTS="$REAL_REPORTS/outputs.json" LOAD_REPORT="$REAL_REPORTS/load.json" \
    TEST_REPORT="$REAL_REPORTS/integration.json" "$PY" -m pytest tests/integration -rA -s || bad=1
  "$PY" scripts/check_iam.py "$REAL_REPORTS/outputs.json" || bad=1
  "$PY" scripts/real_checks.py || bad=1
  [ "$bad" = 0 ] || die "something failed; see above. The stack is still up"
}

cmd_measure() {
  need_tools; need_stack
  [ $# -gt 0 ] || set -- latency cold traces alarms metrics kms
  confirm "This measures: $*. About 1,300 API requests, 10 short changes to the API function's
description to force cold starts, and a lowered alarm threshold for a few minutes, all put
back afterwards. About US\$0.02. The alarms take 10 to 25 minutes: press Enter now and then."
  "$PY" scripts/real_measure.py "$@"
}

cmd_evidence() {
  local dir
  "$PY" scripts/real_evidence.py "$@"
  for dir in results/aws-*; do :; done # the last one is the newest
  tar czf "$HOME/sgtc-evidence.tar.gz" "$dir"
  say "To take it home: CloudShell menu Actions > Download file > sgtc-evidence.tar.gz"
}

cmd_destroy() {
  local n t0 status=0 t try role
  need_tools
  [ -d "$TF_DATA_DIR" ] || tf init -input=false -lockfile=readonly
  n=$(resources)
  [ "$n" != 0 ] || die "Terraform's state is empty. '$0 leftovers' shows what is in the account"
  confirm "This deletes all $n resources of the stack with everything in them: buckets, tables,
queues, logs. It cannot be undone. The recorded data stays in the repository.
The KMS key is scheduled for deletion and AWS removes it after 7 days."
  # Deleting a table while point-in-time recovery is on leaves a backup for 35 days.
  for t in stops speeds meta; do
    aws dynamodb update-continuous-backups --table-name "$PREFIX-$t" \
      --point-in-time-recovery-specification PointInTimeRecoveryEnabled=false >/dev/null 2>&1 || true
  done
  [ -f "$REAL_REPORTS/destroy_count" ] || echo "$n" > "$REAL_REPORTS/destroy_count" # survives a second attempt
  t0=$SECONDS
  # S3 may still deliver an access log into a bucket that has just been emptied.
  for try in 1 2 3; do
    status=0
    tf destroy -auto-approve -input=false -parallelism=5 -var-file=real.tfvars || status=$?
    [ "$status" != 0 ] || break
    say "Attempt $try failed; trying again in 30 s."
    sleep 30
  done
  [ "$status" = 0 ] || die "destroy failed three times. Run it again; '$0 leftovers' shows what is still there"
  printf '{"resources_destroyed": %s, "seconds": %s}\n' "$(cat "$REAL_REPORTS/destroy_count")" "$((SECONDS - t0))" > "$REAL_REPORTS/destroy.json"

  if [ -f "$REAL_REPORTS/before.json" ]; then
    role=$("$PY" -c 'import json,sys; print(json.load(open(sys.argv[1]))["role"] or "")' "$REAL_REPORTS/before.json")
    if [ -n "$role" ]; then
      aws apigateway update-account --patch-operations "op=replace,path=/cloudwatchRoleArn,value=$role" >/dev/null
      say "API Gateway's earlier logging role is back."
    fi
    if [ "$(cat "$REAL_REPORTS/before_welcome")" = 0 ]; then
      aws logs delete-log-group --log-group-name /aws/apigateway/welcome 2>/dev/null || true
    fi
  fi
  # Keep the measurements for 'evidence'; forget the stack.
  if deployed; then mv "$REAL_REPORTS/outputs.json" "$REAL_REPORTS/outputs-destroyed.json"; fi
  (cd "$REAL_REPORTS" && rm -f deployed_at before.json before_welcome destroy_count)
  cmd_leftovers
}

cmd_leftovers() {
  need_tools
  "$PY" scripts/real_leftovers.py --prefix "$PREFIX" ||
    die "something is left. The tagging service can lag by some minutes, so run '$0 leftovers' again; if it stays, run '$0 destroy' or delete it in the console"
}

usage() { sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }

cmd=${1:-}
[ $# -eq 0 ] || shift
case "$cmd" in
  tools | check | guard | plan | deploy | load | test | measure | evidence | destroy | leftovers)
    in_cloudshell
    mkdir -p "$WORK/bin" "$TMPDIR"
    uptime_line
    "cmd_$cmd" "$@" ;;
  *) usage ;;
esac
