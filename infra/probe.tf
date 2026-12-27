# Permission probe, only when var.probe_enabled is true (infra/real.tfvars):
# one small function per Lambda role that tries actions the role must not have.
# It uses the roles as they are, adds no permission and has no trigger.
data "archive_file" "probe" {
  count       = var.probe_enabled ? 1 : 0
  type        = "zip"
  source_file = "${path.module}/probe/probe.py"
  output_path = "${path.module}/build/probe.zip"
}

resource "aws_lambda_function" "probe" {
  for_each         = var.probe_enabled ? local.functions : toset([])
  function_name    = "${local.name}-probe-${each.key}"
  role             = aws_iam_role.fn[each.key].arn
  runtime          = "python3.12"
  handler          = "probe.handler"
  timeout          = 60
  memory_size      = 256
  filename         = data.archive_file.probe[0].output_path
  source_code_hash = data.archive_file.probe[0].output_base64sha256

  environment {
    variables = merge(local.fn_env, {
      PROBE_ROLE = each.key
      KMS_KEY_ID = aws_kms_key.data.arn
    })
  }

  tracing_config {
    mode = "Active"
  }

  # The role may write only to its own function's log group.
  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.fn[each.key].name
  }

  depends_on = [aws_iam_role_policy.fn, aws_cloudwatch_log_group.fn]
}
