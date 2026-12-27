# SQL on the lake, run as a workflow, only when var.analytics_enabled is true
# (infra/real.tfvars). LocalStack's community edition has no Athena or Glue, so
# CI validates this file but does not deploy it.
#
#   Step Functions: ingest each snapshot and wait until all its pages are
#   processed > count the raw records with SQL and compare them with what the
#   Lambda pipeline accepted and rejected > only if they agree, merge them into
#   an Apache Iceberg table (Parquet) > count again > summary by road category.
#
# The SQL is in infra/sql/. It repeats the checks of src/transit/quality.py in
# another language, so the two counts are independent of each other.

locals {
  analytics = var.analytics_enabled ? 1 : 0
  glue_db   = replace(local.name, "-", "_")
  # One line each: the SQL becomes a string inside a JSONata expression.
  sql = { for f in fileset("${path.module}/sql", "*.sql") :
    trimsuffix(f, ".sql") => replace(replace(trimspace(file("${path.module}/sql/${f}")), "\r", ""), "\n", " ")
  }
  sql_text = { for k, v in local.sql : k =>
    replace(replace(v, "__CHECKED__", local.sql["checked"]), "__BUCKET__", aws_s3_bucket.lake.id)
  }
  # Snapshot names reach the SQL only after the ingest Lambda has accepted
  # them, and it accepts digits and underscores only.
  sql_expr = { for k, v in local.sql_text : k => "{% $replace(${jsonencode(v)}, '__SNAPSHOTS__', $names) %}" }
}

resource "aws_glue_catalog_database" "lake" {
  count = local.analytics
  name  = local.glue_db
}

# The raw pages as they are: one JSON object per file with a list of records.
resource "aws_glue_catalog_table" "raw_speed_bands" {
  count         = local.analytics
  name          = "raw_speed_bands"
  database_name = aws_glue_catalog_database.lake[0].name
  table_type    = "EXTERNAL_TABLE"
  parameters = {
    EXTERNAL                    = "TRUE"
    "projection.enabled"        = "true"
    "projection.snapshot.type"  = "injected" # a query has to name its snapshots
    "storage.location.template" = "s3://${aws_s3_bucket.lake.id}/raw/TrafficSpeedBands/snapshot=$${snapshot}/"
  }
  partition_keys {
    name = "snapshot"
    type = "string"
  }
  storage_descriptor {
    location      = "s3://${aws_s3_bucket.lake.id}/raw/TrafficSpeedBands/"
    input_format  = "org.apache.hadoop.mapred.TextInputFormat"
    output_format = "org.apache.hadoop.hive.ql.io.HiveIgnoreKeyTextOutputFormat"
    ser_de_info {
      serialization_library = "org.openx.data.jsonserde.JsonSerDe"
    }
    columns {
      name = "value"
      type = "array<struct<linkid:string,roadname:string,roadcategory:string,speedband:string,minimumspeed:string,maximumspeed:string,startlon:string,startlat:string,endlon:string,endlat:string>>"
    }
  }
}

resource "aws_athena_workgroup" "lake" {
  count         = local.analytics
  name          = local.name
  force_destroy = true
  configuration {
    enforce_workgroup_configuration    = true
    publish_cloudwatch_metrics_enabled = false
    bytes_scanned_cutoff_per_query     = 104857600 # stops a query at 100 MB, US$0.0005
    result_configuration {
      output_location = "s3://${aws_s3_bucket.lake.id}/athena-results/"
      encryption_configuration {
        encryption_option = "SSE_KMS"
        kms_key_arn       = aws_kms_key.data.arn
      }
    }
  }
}

# ---------- The workflow ----------
data "aws_iam_policy_document" "workflow_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["states.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }
  }
}

data "aws_iam_policy_document" "workflow" {
  statement {
    sid       = "Ingest"
    actions   = ["lambda:InvokeFunction"]
    resources = [aws_lambda_function.fn["ingest"].arn]
  }
  statement {
    sid       = "PageSummaries"
    actions   = ["dynamodb:Query"]
    resources = [aws_dynamodb_table.meta.arn]
  }
  statement {
    sid       = "Queries"
    actions   = ["athena:StartQueryExecution", "athena:StopQueryExecution", "athena:GetQueryExecution", "athena:GetQueryResults"]
    resources = ["arn:${data.aws_partition.current.partition}:athena:${var.region}:${local.account_id}:workgroup/${local.name}"]
  }
  statement {
    sid     = "Catalog"
    actions = ["glue:GetDatabase", "glue:GetTable", "glue:GetPartitions", "glue:CreateTable", "glue:UpdateTable"]
    resources = [
      "arn:${data.aws_partition.current.partition}:glue:${var.region}:${local.account_id}:catalog",
      "arn:${data.aws_partition.current.partition}:glue:${var.region}:${local.account_id}:database/${local.glue_db}",
      "arn:${data.aws_partition.current.partition}:glue:${var.region}:${local.account_id}:table/${local.glue_db}/*",
    ]
  }
  statement {
    sid       = "FindFiles"
    actions   = ["s3:ListBucket", "s3:GetBucketLocation"]
    resources = [aws_s3_bucket.lake.arn]
  }
  statement {
    sid       = "ReadRaw"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.lake.arn}/raw/TrafficSpeedBands/*"]
  }
  statement {
    sid     = "Curated"
    actions = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:AbortMultipartUpload"]
    resources = [
      "${aws_s3_bucket.lake.arn}/curated/*",
      "${aws_s3_bucket.lake.arn}/athena-results/*",
    ]
  }
  statement {
    sid       = "DataKey"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey"]
    resources = [aws_kms_key.data.arn]
    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["s3.${var.region}.amazonaws.com", "dynamodb.${var.region}.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "workflow" {
  count              = local.analytics
  name               = "${local.name}-workflow"
  assume_role_policy = data.aws_iam_policy_document.workflow_trust.json
}

resource "aws_iam_role_policy" "workflow" {
  count  = local.analytics
  name   = "${local.name}-workflow"
  role   = aws_iam_role.workflow[0].id
  policy = data.aws_iam_policy_document.workflow.json
}

locals {
  retry_calls = [{ # throttling and short faults of the called service, not a wrong query
    ErrorEquals     = ["Lambda.ServiceException", "Lambda.SdkClientException", "Lambda.TooManyRequestsException", "Athena.TooManyRequestsException", "Athena.InternalServerException"]
    IntervalSeconds = 2
    MaxAttempts     = 4
    BackoffRate     = 2
    JitterStrategy  = "FULL"
  }]
  # Four states per query: start it, wait a second, ask, and go round until it
  # has ended. The ready-made startQueryExecution.sync does the same in one
  # state, but in the real account it reported queries of half a second after
  # 53 and 60 s.
  queries = {
    CreateTable  = { sql = "create", next = "CountRaw" }
    CountRaw     = { sql = "count_raw", next = "RawCounts" }
    Merge        = { sql = "merge", next = "CountCurated" }
    CountCurated = { sql = "count_curated", next = "CuratedCounts" }
    Summarise    = { sql = "summary", next = "Summary" }
  }
  query_states = merge([for name, q in local.queries : {
    (name) = {
      Type     = "Task"
      Resource = "arn:${data.aws_partition.current.partition}:states:::athena:startQueryExecution"
      Arguments = {
        QueryString           = local.sql_expr[q.sql]
        WorkGroup             = local.name
        QueryExecutionContext = { Database = local.glue_db }
      }
      Retry  = local.retry_calls
      Assign = { queryId = "{% $states.result.QueryExecutionId %}" }
      Output = "{% $states.input %}"
      Next   = "${name}Wait"
    }
    "${name}Wait" = { Type = "Wait", Seconds = 1, Next = "${name}Status" }
    "${name}Status" = {
      Type      = "Task"
      Resource  = "arn:${data.aws_partition.current.partition}:states:::athena:getQueryExecution"
      Arguments = { QueryExecutionId = "{% $queryId %}" }
      Retry     = local.retry_calls
      Assign = {
        queryState  = "{% $states.result.QueryExecution.Status.State %}"
        queryReason = "{% $string($states.result.QueryExecution.Status.StateChangeReason) & '' %}"
      }
      Output = "{% $states.input %}"
      Next   = "${name}Ended"
    }
    "${name}Ended" = {
      Type = "Choice"
      Choices = [
        { Condition = "{% $queryState = 'SUCCEEDED' %}", Next = q.next },
        { Condition = "{% $queryState in ['FAILED', 'CANCELLED'] %}", Next = "QueryFailed" },
      ]
      Default = "${name}Wait"
    }
  }]...)
  results = {
    Type      = "Task"
    Resource  = "arn:${data.aws_partition.current.partition}:states:::athena:getQueryResults"
    Arguments = { QueryExecutionId = "{% $queryId %}" }
    Retry     = local.retry_calls
    Output    = "{% $states.input %}"
  }
  first_row = "$states.result.ResultSet.Rows[1].Data"

  workflow = {
    Comment        = "Ingest, reconcile, publish and summarise speed-band snapshots"
    QueryLanguage  = "JSONata"
    TimeoutSeconds = 1200
    StartAt        = "ForEachSnapshot"
    States = merge(local.query_states, {
      QueryFailed = { Type = "Fail", Error = "QueryFailed", Cause = "{% $queryReason %}" }
      ForEachSnapshot = {
        Type           = "Map"
        Items          = "{% $states.input.snapshots %}"
        MaxConcurrency = 2
        ItemProcessor = {
          ProcessorConfig = { Mode = "INLINE" }
          StartAt         = "Ingest"
          States = {
            Ingest = {
              Type     = "Task"
              Resource = "arn:${data.aws_partition.current.partition}:states:::lambda:invoke"
              Arguments = {
                FunctionName = aws_lambda_function.fn["ingest"].arn
                Payload      = { dataset = "TrafficSpeedBands", snapshot = "{% $states.input %}" }
              }
              Retry  = local.retry_calls
              Assign = { run = "{% $states.result.Payload %}", tries = 0 }
              Next   = "PageSummaries"
            }
            # Only pages of this run count: an earlier run of the same snapshot
            # left summaries under the same keys.
            PageSummaries = {
              Type     = "Task"
              Resource = "arn:${data.aws_partition.current.partition}:states:::aws-sdk:dynamodb:query"
              Arguments = {
                TableName              = aws_dynamodb_table.meta.name
                ConsistentRead         = true
                KeyConditionExpression = "pk = :pk AND begins_with(sk, :page)"
                FilterExpression       = "run_id = :run"
                ExpressionAttributeValues = {
                  ":pk"   = { S = "{% 'TrafficSpeedBands#' & $run.snapshot %}" }
                  ":page" = { S = "page#" }
                  ":run"  = { S = "{% $run.run_id %}" }
                }
              }
              Assign = {
                tries = "{% $tries + 1 %}"
                pages = "{% $states.result.Count %}"
                counts = {
                  snapshot = "{% $run.snapshot %}"
                  total    = "{% $sum([$states.result.Items.total.N.$number()]) %}"
                  accepted = "{% $sum([$states.result.Items.accepted.N.$number()]) %}"
                  rejected = "{% $sum([$states.result.Items.rejected.N.$number()]) %}"
                }
              }
              Next = "AllPagesProcessed"
            }
            AllPagesProcessed = {
              Type = "Choice"
              Choices = [
                { Condition = "{% $pages = $run.pages %}", Next = "SnapshotCounts" },
                { Condition = "{% $tries >= 40 %}", Next = "PagesMissing" },
              ]
              Default = "WaitForPages"
            }
            WaitForPages   = { Type = "Wait", Seconds = 3, Next = "PageSummaries" }
            PagesMissing   = { Type = "Fail", Error = "PagesMissing", Cause = "Not every page of the snapshot was processed in time; look in the dead-letter queue." }
            SnapshotCounts = { Type = "Pass", Output = "{% $counts %}", End = true }
          }
        }
        Assign = {
          names    = "{% $join($states.result.(\"'\" & snapshot & \"'\"), ',') %}"
          total    = "{% $sum($states.result.total) %}"
          accepted = "{% $sum($states.result.accepted) %}"
          rejected = "{% $sum($states.result.rejected) %}"
        }
        Output = "{% $states.input %}"
        Next   = "CreateTable"
      }
      RawCounts = merge(local.results, {
        Assign = {
          rawTotal    = "{% $number(${local.first_row}[0].VarCharValue) %}"
          rawAccepted = "{% $number(${local.first_row}[1].VarCharValue) %}"
        }
        Next = "RawAgrees"
      })
      RawAgrees = {
        Type    = "Choice"
        Choices = [{ Condition = "{% $rawTotal = $total and $rawAccepted = $accepted and $total = $accepted + $rejected %}", Next = "Merge" }]
        Default = "RawCountsDiffer"
      }
      RawCountsDiffer = {
        Type  = "Fail"
        Error = "RawCountsDiffer"
        Cause = "{% 'SQL on the raw files counts ' & $rawTotal & ' records, ' & $rawAccepted & ' valid; the pipeline reported ' & $total & ' and ' & $accepted & '. Nothing was published.' %}"
      }
      CuratedCounts = merge(local.results, {
        Assign = {
          stored = "{% $number(${local.first_row}[0].VarCharValue) %}"
          links  = "{% $number(${local.first_row}[1].VarCharValue) %}"
        }
        Next = "CuratedAgrees"
      })
      CuratedAgrees = {
        Type    = "Choice"
        Choices = [{ Condition = "{% $stored = $accepted and $links = $accepted %}", Next = "Summarise" }]
        Default = "CuratedCountsDiffer"
      }
      CuratedCountsDiffer = {
        Type  = "Fail"
        Error = "CuratedCountsDiffer"
        Cause = "{% 'The published table holds ' & $stored & ' rows for ' & $links & ' links; expected ' & $accepted & '.' %}"
      }
      Summary = merge(local.results, {
        Output = {
          total    = "{% $total %}"
          accepted = "{% $accepted %}"
          rejected = "{% $rejected %}"
          stored   = "{% $stored %}"
          rows     = "{% [$states.result.ResultSet.Rows[[1..999]].[Data.VarCharValue]] %}"
        }
        End = true
      })
    })
  }
}

resource "aws_sfn_state_machine" "workflow" {
  count      = local.analytics
  name       = "${local.name}-publish-speeds"
  type       = "STANDARD"
  role_arn   = aws_iam_role.workflow[0].arn
  definition = jsonencode(local.workflow)
  depends_on = [aws_iam_role_policy.workflow, aws_glue_catalog_table.raw_speed_bands, aws_athena_workgroup.lake]
}

resource "aws_cloudwatch_metric_alarm" "workflow_failed" {
  count               = local.analytics
  alarm_name          = "${local.name}-workflow-failed"
  alarm_description   = "The publishing workflow failed, for example because two counts differ."
  namespace           = "AWS/States"
  metric_name         = "ExecutionsFailed"
  dimensions          = { StateMachineArn = aws_sfn_state_machine.workflow[0].arn }
  statistic           = "Sum"
  period              = 60
  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = 0
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]
}

output "analytics" {
  value = var.analytics_enabled ? {
    state_machine = aws_sfn_state_machine.workflow[0].arn
    workgroup     = aws_athena_workgroup.lake[0].name
    database      = aws_glue_catalog_database.lake[0].name
    alarm         = aws_cloudwatch_metric_alarm.workflow_failed[0].alarm_name
    role          = aws_iam_role.workflow[0].name
  } : null
}
