# A small stack of its own: live DataMall data, collected on time. It has no
# public address. The schedules carry an end date, so collecting stops by itself
# even if nobody deletes the stack.
terraform {
  required_version = ">= 1.6"
  required_providers {
    aws     = { source = "hashicorp/aws", version = "6.57.1" }
    archive = { source = "hashicorp/archive", version = "~> 2.7" }
  }
}

variable "region" {
  type    = string
  default = "ap-southeast-1"
}

variable "ends_at" {
  description = "UTC time after which no schedule fires."
  type        = string
}

variable "key_parameter" {
  description = "Name of the SecureString in SSM Parameter Store with the DataMall key. Created by hand, so that Terraform never sees the key."
  type        = string
  default     = "/sg-collector/datamall-key"
}

provider "aws" {
  region = var.region
  default_tags {
    tags = { Project = "sg-collector", ManagedBy = "terraform" }
  }
}

data "aws_caller_identity" "me" {}

locals {
  name  = "sg-collector"
  stops = "08041,08057,08138,09037,09038,09047,09048,09169,09179,14119,14121,14129,14131,14139,14141,14151,14159,14161,14169,14171,14179,14189,92041,92049,92051,92059,92061,92069,92071,92079,92081,92089,93011,93019,93021,93029,93031,93039,93041,93049,93201"
  functions = {
    collect = { handler = "handler.collect", timeout = 240, memory = 768 }
    check   = { handler = "handler.check", timeout = 60, memory = 256 }
  }
  # Singapore time. Keep in step with planned() in handler.py; a test compares them.
  schedules = {
    speed-0630 = { dataset = "speedbands", cron = "cron(30,45 6 * * ? *)" }
    speed-07   = { dataset = "speedbands", cron = "cron(0/15 7-9 * * ? *)" }
    speed-10   = { dataset = "speedbands", cron = "cron(0 10,22,23,0-5 * * ? *)" }
    bus-0630   = { dataset = "busarrival", cron = "cron(30/2 6 * * ? *)" }
    bus-07     = { dataset = "busarrival", cron = "cron(0/2 7-9 * * ? *)" }
    bus-10     = { dataset = "busarrival", cron = "cron(0 10 * * ? *)" }
  }
}

# The stack holds public LTA data for nine days and is then deleted, so it does
# without a key of its own, versions, access logs, backups and traces. Accepted
# findings, with the reasons, in docs/SECURITY.md.
#trivy:ignore:AVD-AWS-0089 #trivy:ignore:AVD-AWS-0090 #trivy:ignore:AVD-AWS-0132
resource "aws_s3_bucket" "data" {
  bucket        = "${local.name}-${data.aws_caller_identity.me.account_id}"
  force_destroy = true
}

resource "aws_s3_bucket_public_access_block" "data" {
  bucket                  = aws_s3_bucket.data.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

#trivy:ignore:AVD-AWS-0024 #trivy:ignore:AVD-AWS-0025
resource "aws_dynamodb_table" "manifest" {  # nosemgrep: terraform.aws.security.aws-dynamodb-table-unencrypted.aws-dynamodb-table-unencrypted
  name         = "${local.name}-manifest"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "pk"
  range_key    = "sk"
  attribute {
    name = "pk"
    type = "S"
  }
  attribute {
    name = "sk"
    type = "S"
  }
}

data "archive_file" "code" {
  type        = "zip"
  source_file = "${path.module}/handler.py"
  output_path = "${path.module}/build/handler.zip"
}

data "aws_iam_policy_document" "lambda_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

data "aws_iam_policy_document" "lambda" {
  statement {
    sid       = "Key"
    actions   = ["ssm:GetParameter"]
    resources = ["arn:aws:ssm:${var.region}:${data.aws_caller_identity.me.account_id}:parameter${var.key_parameter}"]
  }
  statement {
    sid       = "Files"
    actions   = ["s3:GetObject", "s3:PutObject"]
    resources = ["${aws_s3_bucket.data.arn}/raw/*", "${aws_s3_bucket.data.arn}/state/*", "${aws_s3_bucket.data.arn}/checks/*"]
  }
  statement {
    sid       = "FirstRunHasNoState" # without it a missing file answers 403 instead of 404
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.data.arn]
  }
  statement {
    sid       = "Manifest"
    actions   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:Query"]
    resources = [aws_dynamodb_table.manifest.arn]
  }
  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = [for g in aws_cloudwatch_log_group.fn : "${g.arn}:*"]
  }
  statement {
    sid       = "Metrics"
    actions   = ["cloudwatch:PutMetricData"]
    resources = ["*"]
    condition {
      test     = "StringEquals"
      variable = "cloudwatch:namespace"
      values   = ["SgCollector"]
    }
  }
}

resource "aws_iam_role" "lambda" {
  name               = local.name
  assume_role_policy = data.aws_iam_policy_document.lambda_trust.json
}

resource "aws_iam_role_policy" "lambda" {
  name   = local.name
  role   = aws_iam_role.lambda.id
  policy = data.aws_iam_policy_document.lambda.json
}

#trivy:ignore:AVD-AWS-0017
resource "aws_cloudwatch_log_group" "fn" {
  for_each          = local.functions
  name              = "/aws/lambda/${local.name}-${each.key}"
  retention_in_days = 14
}

#trivy:ignore:AVD-AWS-0066
resource "aws_lambda_function" "fn" {  # nosemgrep: terraform.aws.security.aws-lambda-x-ray-tracing-not-active.aws-lambda-x-ray-tracing-not-active
  for_each         = local.functions
  function_name    = "${local.name}-${each.key}"
  role             = aws_iam_role.lambda.arn
  runtime          = "python3.12"
  handler          = each.value.handler
  timeout          = each.value.timeout
  memory_size      = each.value.memory
  filename         = data.archive_file.code.output_path
  source_code_hash = data.archive_file.code.output_base64sha256
  environment {
    variables = {
      BUCKET        = aws_s3_bucket.data.id
      MANIFEST      = aws_dynamodb_table.manifest.name
      KEY_PARAMETER = var.key_parameter
      STOPS         = local.stops
    }
  }
  depends_on = [aws_iam_role_policy.lambda, aws_cloudwatch_log_group.fn]
}

# ---------- Schedules ----------
data "aws_iam_policy_document" "scheduler_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["scheduler.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [data.aws_caller_identity.me.account_id]
    }
  }
}

resource "aws_iam_role" "scheduler" {
  name               = "${local.name}-scheduler"
  assume_role_policy = data.aws_iam_policy_document.scheduler_trust.json
}

resource "aws_iam_role_policy" "scheduler" {
  name = "invoke"
  role = aws_iam_role.scheduler.id
  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = "lambda:InvokeFunction", Resource = [for f in aws_lambda_function.fn : f.arn] }]
  })
}

resource "aws_scheduler_schedule" "collect" {
  for_each                     = local.schedules
  name                         = "${local.name}-${each.key}"
  schedule_expression          = each.value.cron
  schedule_expression_timezone = "Asia/Singapore"
  end_date                     = var.ends_at
  flexible_time_window {
    mode = "OFF"
  }
  target {
    arn      = aws_lambda_function.fn["collect"].arn
    role_arn = aws_iam_role.scheduler.arn
    input    = "{\"dataset\":\"${each.value.dataset}\",\"slot\":\"<aws.scheduler.scheduled-time>\"}"
    retry_policy {
      maximum_retry_attempts       = 3
      maximum_event_age_in_seconds = 600
    }
  }
}

resource "aws_scheduler_schedule" "check" {
  name                         = "${local.name}-check"
  schedule_expression          = "cron(20 10 * * ? *)"
  schedule_expression_timezone = "Asia/Singapore"
  end_date                     = var.ends_at
  flexible_time_window {
    mode = "OFF"
  }
  target {
    arn      = aws_lambda_function.fn["check"].arn
    role_arn = aws_iam_role.scheduler.arn
    input    = "{}"
  }
}

# ---------- Alarms ----------
resource "aws_cloudwatch_metric_alarm" "missing" {
  for_each            = toset(["speedbands", "busarrival"])
  alarm_name          = "${local.name}-missing-${each.key}"
  alarm_description   = "The daily check found planned slots that were not stored."
  namespace           = "SgCollector"
  metric_name         = "SlotsMissing"
  dimensions          = { Dataset = each.key }
  statistic           = "Maximum"
  period              = 86400
  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = 0
  treat_missing_data  = "notBreaching"
}

output "bucket" { value = aws_s3_bucket.data.id }
output "manifest" { value = aws_dynamodb_table.manifest.name }
output "functions" { value = { for k, f in aws_lambda_function.fn : k => f.function_name } }
