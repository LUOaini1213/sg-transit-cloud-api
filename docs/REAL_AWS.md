# How the real run is done

**Status: not done yet.** Everything in this repository has only been deployed
to LocalStack 4.14 (community edition), an AWS emulator in Docker. This page is
the procedure for one short run in a real AWS account, and the places where its
results will go. Until `results/aws-<date>/` exists, every result below says
"missing".

The run takes about 90 minutes, costs less than US$0.50 at list price and ends
with everything deleted. It runs in AWS CloudShell in Singapore
(ap-southeast-1). CloudShell uses the console sign-in, so no access key is
created, and nothing is installed on your own computer.

## Steps

Get the repository into CloudShell (`git clone`, or Actions > Upload file), then:

| | Command | What it does | Cost |
|---|---|---|---|
| 1 | `scripts/real_aws.sh tools` | Downloads Terraform 1.15.9 from HashiCorp's release server and checks its SHA-256 against the value in the script and against HashiCorp's list; installs boto3, pytest and requests at the versions in `requirements.txt`, and Python 3.12 from Amazon's repository if CloudShell has nothing newer than 3.9 | free |
| 2 | `scripts/real_aws.sh check` | Shows account (masked), region, disk space, Lambda quota, and anything of this name already there. Changes nothing | free |
| 3 | `scripts/real_aws.sh guard` | Creates a monthly budget that e-mails you. Asks for the address and stores it nowhere in the repository or in CloudShell | free |
| 4 | `scripts/real_aws.sh plan` | Shows what Terraform would create | free |
| 5 | `scripts/real_aws.sh deploy` | Applies exactly that plan | see below |
| 6 | `scripts/real_aws.sh load` | Sends the recorded data through the pipeline and times it | |
| 7 | `scripts/real_aws.sh test` | Integration tests, IAM check and refusal checks against the real API | |
| 8 | `scripts/real_aws.sh measure` | Latency, cold starts, alarms, traces, metrics, KMS use | |
| 9 | `scripts/real_aws.sh destroy` | Deletes everything, then looks for leftovers | ends the cost |
| 10 | `scripts/real_aws.sh evidence` | Writes the masked results and a file to download. Also works before `destroy`; run last, it includes the clean-up | free |

- Commands that cost money or delete something say what they will do and wait
  for the word `yes`. Anything else stops them.
- The budget only warns. AWS promises new billing data at least once a day, so
  its e-mails can come long after a run of 90 minutes. What ends the cost is
  `destroy`.
- CloudShell ends a session after 20 to 30 minutes without a key press, even
  while a command is running. Press Enter now and then during `test` and
  `measure`.
- A new session keeps the home directory (1 GB: repository, Terraform state,
  results) and wipes the rest, where the programs are. Run `tools` again and
  carry on. Terraform and its AWS provider need 1.5 GB of that temporary space;
  `check` looks whether it is there.
- `deploy` prints a `bench_api.py` command for your own computer. It needs only
  Python with `requests`, no credentials, and measures the API over a normal
  connection in Singapore. CloudShell measures from inside the region.

## What a real account can show and LocalStack cannot

| Question | How it is answered | Result |
|---|---|---|
| Are the narrow IAM policies sufficient? | The whole load and all integration tests run with them; LocalStack community lets every call through | missing |
| Is a forbidden action really refused? | One probe function per role (`infra/probe/probe.py`) runs with the pipeline's own role and tries 19 things it must not do, such as the API role writing to a table. Each role also has a control that must succeed | missing |
| Can the key be used only through the services? | The probe calls KMS directly with each role; the `kms:ViaService` condition must refuse it | missing |
| Is plain HTTP to the buckets refused? | The same signed request over HTTPS (must work) and over HTTP (must be refused), for each bucket. An unsigned request would be refused either way and prove nothing | missing |
| Is the key really used? | Object and log group metadata, and CloudTrail events by role and service | missing |
| Does the DLQ alarm change state? | A page that cannot be processed goes to the DLQ after three receives; the alarm must go to ALARM and notify SNS, and back to OK after the DLQ is emptied | missing |
| Does the p95 latency alarm change state? | Real requests, with the threshold lowered from 1,000 ms to 1 ms for the test and then put back. LocalStack does not evaluate alarms on percentiles | missing |
| Do API Gateway's own error responses carry the security headers? | GET on an unknown route and POST on a read-only route | missing |
| Are requests traced? | Traces of the API in X-Ray, with segment names and times | missing |
| How long is a cold start? | Ten forced cold starts and fifty warm calls, from Lambda's own REPORT lines | missing |
| How fast is the API? | 200 requests per endpoint from CloudShell, and from a computer in Singapore | missing |
| How fast is the load? | 47,995 records, from the first ingest call to the last page summary | missing |
| Does `destroy` leave anything? | A search by tag and by name afterwards | missing |

The probe was tried on LocalStack on 25 December 2026: the emulator let all 19
forbidden actions through and the probe reported all 19 as failures, while its
three controls passed. That is the difference the real run has to show.

## Settings for a real account (`infra/real.tfvars`)

| Setting | Value | Why |
|---|---|---|
| `process_max_concurrency` | 5 | A new account may allow only 10 Lambda copies at once for everything. A throttled batch can count as a receive, and after three receives a good page goes to the DLQ |
| `queue_visibility_timeout_s` | 90 | AWS recommends six times the function timeout (360 s). Three receives would then take 18 minutes in the DLQ test. For permanent use, keep the default 360 |
| `gateway_csp` | `sandbox` | API Gateway puts single quotes around a static header value and does not document how to write `'none'` inside it. The Lambda responses keep the full policy |
| `tag_alarms` | true | Off by default only because tagged alarms break LocalStack's `DescribeAlarms` |
| `probe_enabled` | true | Creates the three probe functions. They add no permission and have no trigger |
| `log_retention_days` | 1 | `destroy` removes the log groups; this covers a failed one |
| `schedule_enabled` | false | Nothing starts by itself |

Preparing the run turned up three mistakes LocalStack does not notice, fixed for
both paths. The access-log bucket had no policy that lets S3 write to it (AWS
accepts that and delivers nothing). The test's own queue did not allow SNS to
send to it, so the alarm message would never have arrived. And the OpenAPI file
went to API Gateway with a YAML anchor in it, which its importer may or may not
resolve; it is now sent as plain JSON.

The provider stays at 6.57.1 on both paths, so the lock file in the repository
covers the real run too. CloudShell has 2 GiB of memory; a full `plan` with
these settings was tried under a limit of 1.5 GB without swap and passed.

## Cost

List prices for ap-southeast-1 from the public AWS price list
(`https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/<service>/current/ap-southeast-1/index.json`,
files dated 10 to 17 December 2026), before any free tier. The units are
estimates; the write units are counted from the fixtures.

| Item | Units in one run | Price | US$ |
|---|---|---|---|
| CloudWatch metrics (10 custom, up to 42 API Gateway detailed), 3 hours | 52 | 0.30 per metric-month | 0.064 |
| DynamoDB writes (one load, one repeated snapshot) | 58,615 | 0.71 per million | 0.042 |
| X-Ray traces | 4,000 | 5.00 per million | 0.020 |
| KMS requests | 5,000 | 0.03 per 10,000 | 0.015 |
| API Gateway requests | 2,500 | 4.25 per million | 0.011 |
| Lambda | 400 GB-s, 3,500 requests | 0.0000166667 per GB-s, 0.20 per million | 0.007 |
| CloudWatch requests, logs | 600 requests, 5 MB | 0.01 per 1,000, 0.70 per GB | 0.010 |
| KMS key, 3 hours | 1 | 1.00 per month | 0.004 |
| S3 writes | 700 | 0.005 per 1,000 | 0.004 |
| Alarms, 3 hours | 6 | 0.10 per alarm-month | 0.002 |
| SQS, DynamoDB reads, storage, SNS | | | 0.005 |
| **Total** | | | **about 0.18** |

Left running and unused it costs about US$0.06 a day (KMS key 0.033, alarms
0.020, queue polling 0.009). CloudShell and AWS Budgets notifications are free.

## What stays after `destroy`

- The KMS key, for its waiting period of 7 days. AWS does not bill a key that
  is scheduled for deletion and removes it by itself.
- The budget, until `scripts/real_aws.sh guard remove`.
- The role `AWSServiceRoleForAPIGateway`, which API Gateway makes for itself in
  every account that has an API. Free.
- X-Ray traces (30 days), metric history and CloudTrail events. Free, and they
  cannot be deleted.

`destroy` takes care of three things Terraform does not: it turns off
point-in-time recovery first (deleting a table with it on leaves a backup for
35 days), it puts back the account's earlier API Gateway logging role if there
was one, and it removes the `/aws/apigateway/welcome` log group that API
Gateway creates.

## If something goes wrong

- **`deploy` stops half way.** Read the error, then `plan` and `deploy` again,
  or `destroy`. Terraform knows what it has created.
- **`load` does not finish.** It prints the last errors of the processing
  function. `AccessDenied` there means a policy is too narrow, which is one of
  the things the run is for: note the action named in the message.
- **`destroy` fails.** Run it again. `leftovers` lists what is still there.
- **The CloudShell home directory is lost.** The state is gone with it. Every
  resource is named `sgtc-dev-*` and tagged `Project = sg-transit-cloud-api`;
  `leftovers` lists them, and they can be deleted in the console.

## For permanent use

The run above is a test. A permanent deployment would also need:

1. State in an S3 backend with locking, encrypted, in a separate account.
2. A deploy role assumed through GitHub OIDC, limited to the `sgtc-*` names.
3. The live source: `SOURCE_MODE=live`, `transit.sources.DataMallHttpSource`
   (unit-tested against a fake server), the DataMall key in Secrets Manager and
   `secretsmanager:GetSecretValue` on that one secret for the ingest role. The
   replay bucket would go.
4. `schedule_enabled = true` (speed bands every 15 minutes, bus stops daily at
   03:00 Singapore time) and the default timeouts.
5. Someone subscribed to the `sgtc-<env>-alarms` topic.
6. AWS WAF in front of the API, and API keys if it is not meant to be public.
