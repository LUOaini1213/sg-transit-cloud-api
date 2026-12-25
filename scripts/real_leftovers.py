"""What is still in the account after destroy.

Looks twice: by the Project tag and by the name prefix, because the tagging API
does not cover IAM roles, API Gateway's own log group or DynamoDB backups, and
because a resource whose tags were lost would hide from a tag search.

Prints two lists. "Left behind" should be empty (exit 1 if it is not). "Known
to stay" is what AWS keeps on its own: the KMS key in its waiting period and a
few things that cost nothing.

--by-hand is for the case that Terraform cannot delete the rest because its
state is gone: it adds where to click and in which order.

Usage: python scripts/real_leftovers.py [--prefix sgtc-dev] [--project sg-transit-cloud-api] [--by-hand]
"""
import argparse
import pathlib
import sys

import boto3
from botocore.exceptions import ClientError

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import real_common as rc  # noqa: E402

WELCOME = "/aws/apigateway/welcome"  # API Gateway creates it when the logging role is set

# The public address goes first, then what calls or writes to the rest, so that
# nothing comes back. The key goes last, because the data is encrypted with it.
BY_HAND = [
    (("REST API",), "API Gateway > APIs: select it, Delete. This closes the public address"),
    (("schedule rule",), "EventBridge > Rules: select, Delete"),
    (("Lambda function",), "Lambda > Functions: select, Actions > Delete"),
    (("workflow",), "Step Functions > State machines: select, Delete"),
    (("Athena workgroup",), "Athena > Workgroups: select, Actions > Delete, with its saved queries"),
    (("Glue database",), "AWS Glue > Databases: select, Delete. This deletes its tables too"),
    (("SQS queue", "test queue"), "SQS > Queues: select, Delete"),
    (("DynamoDB table",), "DynamoDB > Tables: select, Delete, without a backup"),
    (("S3 bucket",), "S3 > Buckets: select, Empty, and when it is empty, Delete"),
    (("log group",), "CloudWatch > Log groups: select, Actions > Delete"),
    (("alarm",), "CloudWatch > Alarms > All alarms: select, Actions > Delete"),
    (("SNS topic",), "SNS > Topics: select, Delete"),
    (("IAM role",), "IAM > Roles: select, Delete"),
    (("KMS alias", "KMS key"), "KMS > Customer managed keys: select, Key actions > Schedule key deletion, 7 days"),
]


def _pages(client, op, key, **kw):
    return [x for p in client.get_paginator(op).paginate(**kw) for x in p.get(key) or []]


def by_name(prefix, client):
    """[(kind, name)] for everything whose name starts with the prefix. A lookup
    that fails is itself reported as left behind: not looking is not finding
    nothing."""
    c, found = client, []

    def starts(names):
        return [n for n in names if n.startswith(prefix)]

    def queues(p):
        return [u.rsplit("/", 1)[1] for u in c("sqs").list_queues(QueueNamePrefix=p).get("QueueUrls", [])]

    def log_groups(p):
        return [g["logGroupName"] for g in _pages(c("logs"), "describe_log_groups", "logGroups", logGroupNamePrefix=p)]
    lookups = [
        ("S3 bucket", lambda: starts(b["Name"] for b in c("s3").list_buckets()["Buckets"])),
        ("DynamoDB table", lambda: starts(_pages(c("dynamodb"), "list_tables", "TableNames"))),
        ("SQS queue", lambda: queues(prefix)),
        ("test queue", lambda: queues("itest-alarm-probe")),
        ("SNS topic", lambda: starts(t["TopicArn"].rsplit(":", 1)[1] for t in _pages(c("sns"), "list_topics", "Topics"))),
        ("Lambda function", lambda: starts(f["FunctionName"] for f in _pages(c("lambda"), "list_functions", "Functions"))),
        ("REST API", lambda: starts(a["name"] for a in _pages(c("apigateway"), "get_rest_apis", "items"))),
        ("log group", lambda: log_groups(f"/aws/lambda/{prefix}") + log_groups(f"/aws/apigateway/{prefix}")),
        ("alarm", lambda: [a["AlarmName"] for a in _pages(c("cloudwatch"), "describe_alarms", "MetricAlarms", AlarmNamePrefix=prefix)]),
        ("schedule rule", lambda: [r["Name"] for r in c("events").list_rules(NamePrefix=prefix)["Rules"]]),
        ("workflow", lambda: starts(m["name"] for m in _pages(c("stepfunctions"), "list_state_machines", "stateMachines"))),
        ("Athena workgroup", lambda: starts(w["Name"] for w in c("athena").list_work_groups()["WorkGroups"])),
        ("Glue database", lambda: [d["Name"] for d in _pages(c("glue"), "get_databases", "DatabaseList")
                                   if d["Name"].startswith(prefix.replace("-", "_"))]),
        ("IAM role", lambda: starts(r["RoleName"] for r in _pages(c("iam"), "list_roles", "Roles"))),
        ("KMS alias", lambda: [a["AliasName"] for a in _pages(c("kms"), "list_aliases", "Aliases")
                               if a["AliasName"].startswith(f"alias/{prefix}")]),
    ]
    for kind, look in lookups:
        try:
            found += [(kind, name) for name in look()]
        except ClientError as exc:
            found.append(("not checked", f"{kind}: {exc.response['Error']['Code']}"))
    return found


def key_state(arn, kms):
    try:
        m = kms.describe_key(KeyId=arn)["KeyMetadata"]
        return m["KeyState"], m.get("DeletionDate")
    except ClientError as exc:
        return exc.response["Error"]["Code"], None


def by_tag(project, client):
    """(left, staying) from the tagging API. It can list a resource for a while
    after it is gone, so a name found only here is reported as such."""
    left, staying = [], []
    for r in _pages(client("resourcegroupstaggingapi"), "get_resources", "ResourceTagMappingList",
                    TagFilters=[{"Key": "Project", "Values": [project]}]):
        arn = r["ResourceARN"]
        if ":kms:" in arn and ":key/" in arn:
            state, when = key_state(arn, client("kms"))
            if state == "PendingDeletion":
                staying.append(("KMS key", f"deleted on {when:%Y-%m-%d} by AWS, not billed while it waits"))
            elif state != "NotFoundException":
                left.append(("KMS key", f"state {state}, US$1 a month"))
        else:
            left.append(("tagged", arn.split(":", 5)[5]))
    return left, staying


def known_to_stay(prefix, client):
    """For information only, so a lookup that fails is just mentioned."""
    lookups = [
        lambda: [("DynamoDB system backup", b["BackupName"])
                 for b in _pages(client("dynamodb"), "list_backups", "BackupSummaries", BackupType="SYSTEM")
                 if b["TableName"].startswith(prefix)],
        lambda: [("service-linked role", f"{r['RoleName']}, made by API Gateway, free")
                 for r in _pages(client("iam"), "list_roles", "Roles", PathPrefix="/aws-service-role/ops.apigateway.amazonaws.com/")],
        lambda: [("log group", f"{g['logGroupName']}, made by API Gateway, holds one line")
                 for g in _pages(client("logs"), "describe_log_groups", "logGroups", logGroupNamePrefix=WELCOME)],
    ]
    staying = []
    for look in lookups:
        try:
            staying += look()
        except ClientError as exc:
            staying.append(("not checked", f"{exc.operation_name}: {exc.response['Error']['Code']}"))
    return staying


def scan(prefix, project, client=boto3.client):
    named = by_name(prefix, client)
    tagged, staying = by_tag(project, client)
    names = {n for _, n in named}
    # list a tagged resource once: drop it if a name search already found it
    extra = [(k, n) for k, n in tagged if k == "KMS key" or not any(x in n for x in names)]
    return named + extra, staying + known_to_stay(prefix, client)


def by_hand(left):
    """The left-behind list as numbered steps for the console."""
    lines, step = [], 0
    for kinds, where in BY_HAND:
        names = [name for kind, name in left if kind in kinds]
        if names:
            step += 1
            lines += [f"{step}. {where}", *(f"     {n}" for n in names)]
    known = {kind for kinds, _ in BY_HAND for kind in kinds}
    rest = [f"     {kind}: {name}" for kind, name in left if kind not in known]
    if rest:
        lines += ["Listed by tag only, or not checked. The tag list can be some minutes behind, so look at these last:", *rest]
    return lines


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--prefix", default="sgtc-dev")
    ap.add_argument("--project", default="sg-transit-cloud-api")
    ap.add_argument("--by-hand", action="store_true")
    a = ap.parse_args(argv)
    left, staying = scan(a.prefix, a.project)
    print(f"Left behind ({len(left)}):")
    for kind, name in left:
        print(f"  {kind}: {name}")
    print(f"Known to stay ({len(staying)}):")
    for kind, name in staying:
        print(f"  {kind}: {name}")
    print("Also staying, free and not deletable: X-Ray traces (30 days), CloudWatch metric history, CloudTrail events.")
    if left and a.by_hand:
        print(f"\nTo delete them in the AWS console, region {rc.REGION}, in this order:")
        print("\n".join(by_hand(left)))
    rc.save("leftovers", {"left_behind": left, "known_to_stay": staying})
    return 1 if left else 0


if __name__ == "__main__":
    sys.exit(main())
