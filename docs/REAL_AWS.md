# How the real run is done

**Status: done once, on 25 December 2026**, in Mumbai (ap-south-1). The results
are in [results/aws-2026-12-25/](../results/aws-2026-12-25/README.md). This page
is the procedure, and what the run answered that LocalStack, the emulator CI
uses, cannot. The stack was up for about 50 minutes.

The run takes about two hours, costs less than US$0.50 at list price and ends
with everything deleted. It runs in AWS CloudShell in Singapore
(ap-southeast-1) or, for an account from the new AWS sign-up, which gives no
choice of region, in Mumbai (ap-south-1). CloudShell uses the console sign-in, so no access key is
created, and nothing is installed on your own computer.

## Steps

### Get the project into CloudShell

1. On your own computer, in the folder of this repository, pack the branch into
   one file (about 1 MB):

   ```bash
   git archive --format=tar.gz --prefix=sg-transit-cloud-api/ -o ../cloud.tar.gz feature/real-aws
   ```

   Once the branch is merged, leave out steps 1 and 5 and run `git clone` with
   the address of the repository in CloudShell instead. Before that, a clone does
   not contain these scripts.
2. Sign in to the AWS console. A user with administrator rights is better than
   the root user; both work.
3. At the top right, choose the region **Asia Pacific (Singapore) ap-southeast-1**.
   An account from the new sign-up (AWS Builder ID) made in Singapore is tied to
   **Asia Pacific (Mumbai) ap-south-1**; the scripts accept both.
4. Open CloudShell: the `>_` icon in the top bar. Use the tab that opens. Do not
   choose "Create VPC environment": such an environment deletes its home folder
   when it times out, and Terraform's state is in there.
5. In CloudShell, **Actions > Upload file**, choose `cloud.tar.gz`, and when it is
   uploaded type

   ```bash
   tar xzf cloud.tar.gz && cd sg-transit-cloud-api
   ```

### Run it

Type the commands in this order. A good step ends with `Done. Next: ...`, which
names the next command. If the last line starts with `STOP:`, read it: it says
what to do.

| | Command | You answer | Takes about | A good run also says |
|---|---|---|---|---|
| 6 | `scripts/real_aws.sh tools` | `yes` | 2 min | `Terraform v1.15.9` |
| 7 | `scripts/real_aws.sh check` | | 20 s | `All good.` |
| 8 | `scripts/real_aws.sh guard` | Enter for a limit of US$1, your e-mail address, `yes` | 1 min | `Budget set.` |
| 9 | `scripts/real_aws.sh plan` | | 2 min | `Plan: 174 to add, 0 to change, 0 to destroy.` |
| 10 | `scripts/real_aws.sh deploy` | `yes`. **Cost starts here** | 5 to 10 min | `Apply complete!` |
| 11 | **Actions > Download file**, `/home/cloudshell-user/sgtc-state.tar.gz` | | 1 min | the file is on your computer |
| 12 | `scripts/real_aws.sh load` | `yes` | 5 min | `"dlq_messages": 0` |
| 13 | `scripts/real_aws.sh test`, **stay at the keyboard** | `yes` | 10 to 25 min | `14 passed`, `0 failed` |
| 14 | `scripts/real_aws.sh measure`, **stay at the keyboard** | `yes` | 20 to 35 min | |
| 14a | `scripts/real_aws.sh analytics` | `yes` | 4 min | `8 checks, 0 failed` |
| 15 | `scripts/real_aws.sh destroy` | `yes`. **Cost ends here** | 5 to 10 min | `Left behind (0)`, `The cost has ended.` |
| 16 | `scripts/real_aws.sh evidence` | | 10 s | `masked and searched again: clean` |
| 17 | **Actions > Download file**, `/home/cloudshell-user/sgtc-evidence.tar.gz` | | 1 min | the file is on your computer |

- **To stop at any point after step 10, run `scripts/real_aws.sh destroy`.** It
  works after a failed step too. Do not leave it for another day before it has
  said `Left behind (0)`.
- **Stay at the keyboard** means: press Enter every few minutes. CloudShell ends
  a session after 20 to 30 minutes without a key press, even while a command is
  running.
- **If CloudShell closes**, open it again in the same region, type
  `cd sg-transit-cloud-api`, run `tools` again and then the step that was
  interrupted. The home folder with the project, Terraform's state and the
  results is still there; only the programs are gone. The first line of every
  command says whether the stack is up, half deployed or half deleted.
- **A single measurement can be repeated**, for example
  `scripts/real_aws.sh measure alarms`. The names are `latency`, `cold`,
  `traces`, `alarms`, `metrics` and `kms`.
- Commands that cost money or delete something say what they will do and wait
  for the word `yes`. Anything else stops them.
- Optional, between steps 12 and 13: `load` prints a `bench_api.py` command for
  your own computer. Run it there in the folder of this repository. It takes
  about 4 minutes, needs only Python with `requests`, no AWS sign-in, and
  measures the API over a normal connection in Singapore. To include it, upload
  `latency-laptop.json` before step 16 and type
  `mv ~/latency-laptop.json reports/real/`.

What the commands do in detail:

- `tools` downloads Terraform 1.15.9 from HashiCorp's release server and checks
  its SHA-256 against the value in the script and against HashiCorp's list. It
  installs boto3, pytest and requests at the versions in `requirements.txt`, and
  Python 3.12 from Amazon's repository if CloudShell has nothing newer than 3.9.
  Terraform and its AWS provider need 1.5 GB of temporary space; `check` looks
  whether it is there.
- `guard` creates an AWS Budgets budget that e-mails you at 50 % and 100 % of the
  limit. It asks for the address and stores it nowhere in CloudShell or in the
  repository. The default limit is US$1 for the whole account, because a
  forgotten stack costs about US$1.90 a month and would never reach a higher one;
  with US$1 the first e-mail comes after about a week.
  Credits and refunds are left out of the count: an account that pays with
  credits would otherwise show US$0. The budget also has a forecast warning, but
  AWS makes no forecast before about 5 weeks of use. The budget only warns, and
  AWS promises new billing data once a day, so its e-mails can come long after
  the run. `deploy` refuses to start without it; `deploy without-budget` is there
  for an account that may not use AWS Budgets, and asks twice.
- `deploy` applies exactly the plan that `plan` showed.
- `test` first clears what an interrupted test run left in the queues, then runs
  the integration tests, the IAM check and the refusal checks.
- `analytics` runs the publishing workflow of `infra/analytics.tf` four times: on
  all snapshots, again, with five planted records among the raw files, and
  after they are removed. It compares the workflow's summary with the API's.
- `evidence` writes the masked results. It also works before `destroy`; run last,
  it includes the clean-up.

## What a real account can show and LocalStack cannot

| Question | How it is answered | Result |
|---|---|---|
| Are the narrow IAM policies sufficient? | The whole load and all integration tests run with them; LocalStack community lets every call through | Yes: 47,995 records loaded, 14 of 14 tests passed |
| Is a forbidden action really refused? | One probe function per role (`infra/probe/probe.py`) runs with the pipeline's own role and tries 19 things it must not do, such as the API role writing to a table. AWS has to name the action it refused, so a refusal for another reason does not count. Each role also has a control that must succeed | Yes: all 19 refused, 3 controls allowed |
| Can the key be used only through the services? | The probe calls KMS directly with each role, with an action the role has (`GenerateDataKey`, for the API role `Decrypt`); so only the `kms:ViaService` condition can refuse it | Yes: refused for all three roles |
| Is plain HTTP to the buckets refused? | The same signed request over HTTPS (must work) and over HTTP (must be refused), for each bucket. An unsigned request would be refused either way and prove nothing | Yes, for all three buckets |
| Is the key really used? | Object and log group metadata, and CloudTrail events by role and service | Yes: 4 of 4 objects and log groups; 247 CloudTrail events read |
| Does the DLQ alarm change state? | A page that cannot be processed goes to the DLQ after three receives; the alarm must go to ALARM and notify SNS, and back to OK after the DLQ is emptied | Yes: to ALARM at 14:58:12, back to OK at 15:08:12 UTC |
| Does the p95 latency alarm change state? | Real requests, with the threshold lowered from 1,000 ms to 1 ms for the test and then put back. LocalStack does not evaluate alarms on percentiles | Yes: to ALARM at 15:09:44, back to OK at 15:10:54 UTC |
| Do API Gateway's own error responses carry the security headers? | GET on an unknown route and POST on a read-only route | Yes: 3 of 3 checks |
| Are requests traced? | Traces of the API in X-Ray, with segment names and times | Yes: 1,000 traces, none with an error |
| How long is a cold start? | Ten forced cold starts and fifty warm calls, from Lambda's own REPORT lines | First call p50 1,298 ms, of which 317 ms initialisation; warm 20 ms |
| How fast is the API? | 200 requests per endpoint from CloudShell, and from a computer in Singapore | p50 19 to 195 ms in the region, 112 to 314 ms from Singapore |
| How fast is the load? | 47,995 records, from the first ingest call to the last page summary | 40.9 s, 1,173 records a second |
| Do two separate programs count the same? | SQL in Athena on the raw files against the counts of the Lambda pipeline, before anything is published | Yes: 43,869 readings, 43,855 valid; 49 of 49 groups of the summary equal the API's |
| Does a planted fault stop the workflow? | Five extra valid records among the raw files | Yes: stopped after 10.4 s, table unchanged, alarm raised |
| Does `destroy` leave anything? | A search by tag and by name afterwards | No. All 174 resources deleted. The tag search still listed one trigger that no longer existed |

The probe was tried on LocalStack on 25 December 2026: the emulator let all 19
forbidden actions through and the probe reported all 19 as failures, while its
three controls passed. AWS refused all 19.

## Settings for a real account (`infra/real.tfvars`)

| Setting | Value | Why |
|---|---|---|
| `process_max_concurrency` | 5 | A new account may allow only 10 Lambda copies at once for everything. A throttled batch can count as a receive, and after three receives a good page goes to the DLQ |
| `queue_visibility_timeout_s` | 90 | AWS recommends six times the function timeout (360 s). Three receives would then take 18 minutes in the DLQ test. For permanent use, keep the default 360 |
| `throttle_rate`, `throttle_burst` | 10, 20 | The API is public and has no key. API Gateway applies the limit to each method, so the six methods together let through about 60 requests a second instead of 300. `bench_api.py` stays at 8 a second |
| `gateway_csp` | `sandbox` | API Gateway puts single quotes around a static header value and does not document how to write `'none'` inside it. The Lambda responses keep the full policy |
| `tag_alarms` | true | Off by default only because tagged alarms break LocalStack's `DescribeAlarms` |
| `analytics_enabled` | true | Athena, the Glue catalogue and the Step Functions workflow. LocalStack's community edition has no Athena |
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

**Worst case.** The address is hard to guess, but whoever has it can call it. Six
methods at 10 requests a second are 216,000 requests an hour: US$0.92 for the
requests and, estimated, US$0.50 for Lambda, reads, logs and traces, so about
US$1.50 an hour or US$35 a day. The limit is a target that AWS does not
guarantee, and AWS advises against relying on it to control cost. The budget
e-mail can come a day later. What stops it is `destroy`.

## What stays after `destroy`

- The KMS key, for its waiting period of 7 days. AWS does not bill a key that
  is scheduled for deletion and removes it by itself.
- The budget, until `scripts/real_aws.sh guard remove`.
- The role `AWSServiceRoleForAPIGateway`, which API Gateway makes for itself in
  every account that has an API. Free.
- X-Ray traces (30 days), metric history and CloudTrail events. Free, and they
  cannot be deleted.

`destroy` takes care of four things Terraform does not: it turns off
point-in-time recovery first (deleting a table with it on leaves a backup for
35 days), it puts back the account's earlier API Gateway logging role if there
was one, it removes the `/aws/apigateway/welcome` log group that API Gateway
creates, and it deletes the queue `itest-alarm-probe` if a test run was cut off
before it could do that. If CloudShell closes before these steps, the next
`destroy` finishes them.

## If something goes wrong

- **Anything fails and you want to stop.** `scripts/real_aws.sh destroy`.
- **`deploy` stops half way**, or CloudShell closes during it. Every command then
  says `A deploy was interrupted`. Run `plan` and `deploy` again, or `destroy`.
  Terraform's state file knows what exists. A resource that was being created in
  the very moment of the interruption can be missing from it: then the next
  `deploy` stops with "already exists". Run `destroy`, then `leftovers`, which
  finds the rest by name.
- **`load` does not finish.** It prints the last errors of the processing
  function. `AccessDenied` there means a policy is too narrow, which is one of
  the things the run is for: note the action named in the message.
- **`test` or `measure` fails.** The stack is still up. Keep the text on the
  screen, then go on with the next step, repeat this one, or run `destroy`. In
  the permission checks, `refused for another reason` or `action not named` is a
  finding to write down, not a broken stack.
- **`destroy` fails.** Run it again. `leftovers` lists what is still there.

### If Terraform's state is lost

Terraform can only delete what is in its state, `infra/terraform.tfstate` in
CloudShell's home folder. AWS keeps that folder for 120 days after the last
session. `deploy` packs the state into `sgtc-state.tar.gz`, which step 11 brings to
your computer. It holds the account id, so it must not be committed (git ignores
the name).

With the copy: do steps 2 to 6 again, upload `sgtc-state.tar.gz` as well
(**Actions > Upload file**), and in the folder `sg-transit-cloud-api` type

```bash
tar xzf ~/sgtc-state.tar.gz
scripts/real_aws.sh destroy
```

Without it: `scripts/real_aws.sh leftovers` finds everything by its name
(`sgtc-dev-*`) and its tag (`Project = sg-transit-cloud-api`) and prints numbered
steps: where to click in the console and in which order. The API goes first,
because that closes the public address; the KMS key goes last. Then run
`leftovers` again until it says `Left behind (0)`.

If only the state file is damaged, unpack the same copy. If there is none, look
for `infra/terraform.tfstate.backup`, where Terraform keeps the version before the
last change (there is none after a first deploy): copy it to
`infra/terraform.tfstate`, then run `destroy` and `leftovers`.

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
