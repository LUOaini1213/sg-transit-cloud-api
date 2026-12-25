# Settings for one short run in a real AWS account (scripts/real_aws.sh).
# The defaults and test.tfvars are for LocalStack.

schedule_enabled   = false # nothing runs unless it is started by hand
log_retention_days = 1     # destroy removes the log groups; this covers a failed destroy

# AWS recommends a visibility timeout of six times the function timeout
# (360 s here). A page that always fails is received three times before it
# reaches the DLQ, so with 360 s the DLQ test alone would take 18 minutes. 90 s
# is still above the function timeout, and the concurrency limit below avoids
# throttling, which is the case the recommendation is about.
process_timeout_s          = 60
queue_visibility_timeout_s = 90
process_max_concurrency    = 5

# The API is public and has no key, so this is what limits the bill if someone
# floods it. API Gateway counts per method: six methods, 60 requests/s in all.
# scripts/bench_api.py runs against it at 8 requests/s.
throttle_rate  = 10
throttle_burst = 20

tag_alarms    = true
probe_enabled = true

analytics_enabled = true

# A static header value is delimited by single quotes, and AWS does not document
# how to put quotes inside it, so the 'none' keywords of the default may be
# refused. "sandbox" needs no quotes.
gateway_csp = "sandbox"
