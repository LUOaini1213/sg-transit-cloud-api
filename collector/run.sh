#!/usr/bin/env bash
# The collector in a real account, from AWS CloudShell. scripts/real_aws.sh tools first.
#   collector/run.sh plan | apply | first | status | destroy
# apply and destroy are Terraform's own and ask for "yes".
set -euo pipefail
cd "$(dirname "$0")"
export TF_DATA_DIR=/tmp/sgtc/collector-data CHECKPOINT_DISABLE=1 AWS_PAGER="" TF_VAR_region=${AWS_REGION:-ap-southeast-1}
export TF_VAR_ends_at=${ENDS_AT:-2027-01-04T02:45:00Z}
PATH="/tmp/sgtc/bin:$PATH"
case "${1:-}" in
  plan) terraform init -input=false -lockfile=readonly >/dev/null; terraform plan -input=false ;;
  apply) terraform init -input=false -lockfile=readonly >/dev/null; terraform apply -input=true ;;
  first) # one slot now, as the scheduler would send it
    for d in speedbands busarrival; do
      aws lambda invoke --function-name sg-collector-collect --cli-binary-format raw-in-base64-out --cli-read-timeout 260 \
        --payload "{\"dataset\":\"$d\",\"slot\":\"$(date -u +%Y-%m-%dT%H:%M:00Z)\"}" /tmp/out.json --query FunctionError --output text
      cut -c1-600 /tmp/out.json; echo
    done ;;
  status)
    for d in speedbands busarrival; do
      echo "$d: $(aws dynamodb query --table-name sg-collector-manifest --key-condition-expression 'pk = :p' \
        --expression-attribute-values "{\":p\":{\"S\":\"$d\"}}" --select COUNT --query Count --output text) slots; the last:"
      aws dynamodb query --table-name sg-collector-manifest --key-condition-expression 'pk = :p' --no-scan-index-forward --limit 3 \
        --expression-attribute-values "{\":p\":{\"S\":\"$d\"}}" --query 'Items[].[sk.S,rows.N,late_s.N,pull_s.S,unchanged.S,no_reading.N]' --output text
    done
    aws s3 cp "s3://$(terraform output -raw bucket)/checks/$(TZ=Asia/Singapore date +%F).json" - 2>/dev/null || echo "no daily check yet" ;;
  destroy) terraform destroy -input=true; echo "The key stays in Parameter Store until: aws ssm delete-parameter --name /sg-collector/datamall-key" ;;
  *) sed -n 2,5p "$0"; exit 2 ;;
esac
