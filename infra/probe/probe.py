"""Permission probe: runs with one of the pipeline's own roles and tries
actions that role must not have, plus one it must have.

LocalStack community accepts every call, so only a real account can show that
a forbidden action is refused. The roles trust the Lambda service and nobody
else, so the way to act as one of them without loosening its trust policy is a
function that has it. probe.tf creates these functions only when
var.probe_enabled is true, and nothing can reach them except someone with
lambda:InvokeFunction in the account.

The list of attempts is fixed here; the event cannot add to it. Each role has a
control that must be allowed, so a probe that cannot reach AWS at all is not
mistaken for one that was refused. Reads aim at objects and items that exist:
S3 also answers 403 for a missing object when the caller may not list the
bucket, which would look like a refusal by policy.

AWS names the action it refused, and it has to be the one the row is about. If
the API role were allowed s3:GetObject by mistake, reading a raw page would
still end in AccessDenied, because the role may not use the key through S3.
"""
import base64
import json
import os
import re

import boto3

REFUSED = {"AccessDenied", "AccessDeniedException", "AuthorizationError", "AuthorizationErrorException"}
KEY = "permission-probe"  # written nowhere unless a refusal is missing


def _put(table_env, item):
    return lambda c, e: c("dynamodb").put_item(TableName=os.environ[table_env], Item=item)


def _direct_kms(c, e):
    return c("kms").generate_data_key(KeyId=os.environ["KMS_KEY_ID"], KeySpec="AES_256")


def _direct_decrypt(c, e):
    """On a few bytes that scripts/real_checks.py encrypted with the same key.
    The API role has kms:Decrypt, so only the kms:ViaService condition can refuse."""
    return c("kms").decrypt(KeyId=os.environ["KMS_KEY_ID"], CiphertextBlob=base64.b64decode(e["ciphertext"]))


def _send(c, e):
    return c("sqs").send_message(QueueUrl=os.environ["QUEUE_URL"], MessageBody=KEY)


def _replay_manifest(c, e):
    return c("s3").get_object(Bucket=os.environ["REPLAY_BUCKET"], Key="datamall/manifest.json")


def _raw_page(c, e):
    return c("s3").get_object(Bucket=os.environ["RAW_BUCKET"], Key=e["raw_key"])


def _write_lake(prefix):
    return lambda c, e: c("s3").put_object(Bucket=os.environ["RAW_BUCKET"], Key=f"{prefix}/{KEY}.json", Body=b"{}")


STOP = {"code": {"S": KEY}, "gh6": {"S": KEY}}

# role -> (expected, action, what is tried, call)
CHECKS = {
    "api": [
        ("allow", "dynamodb:GetItem", "read one bus stop (control)",
         lambda c, e: c("dynamodb").get_item(TableName=os.environ["STOPS_TABLE"], Key={"code": {"S": "01012"}})),
        ("deny", "dynamodb:PutItem", "write a bus stop", _put("STOPS_TABLE", STOP)),
        ("deny", "dynamodb:DeleteItem", "delete a bus stop",
         lambda c, e: c("dynamodb").delete_item(TableName=os.environ["STOPS_TABLE"], Key={"code": {"S": KEY}})),
        ("deny", "dynamodb:Scan", "read the whole stops table",
         lambda c, e: c("dynamodb").scan(TableName=os.environ["STOPS_TABLE"], Limit=1)),
        ("deny", "s3:GetObject", "read a raw page", _raw_page),
        ("deny", "sqs:SendMessage", "put a message on the page queue", _send),
        ("deny", "kms:Decrypt", "use the key directly, not through a service", _direct_decrypt),
    ],
    "ingest": [
        ("allow", "s3:GetObject", "read the replay manifest (control)", _replay_manifest),
        ("deny", "s3:ListBucket", "list the replay bucket outside datamall/",
         lambda c, e: c("s3").list_objects_v2(Bucket=os.environ["REPLAY_BUCKET"], MaxKeys=1)),
        ("deny", "s3:GetObject", "read back a raw page", _raw_page),
        ("deny", "s3:PutObject", "write to the rejected zone", _write_lake("rejected")),
        ("deny", "dynamodb:PutItem", "write a bus stop", _put("STOPS_TABLE", STOP)),
        ("deny", "sqs:ReceiveMessage", "read the page queue",
         lambda c, e: c("sqs").receive_message(QueueUrl=os.environ["QUEUE_URL"], MaxNumberOfMessages=1)),
        ("deny", "cloudwatch:PutMetricData", "publish under another namespace",
         lambda c, e: c("cloudwatch").put_metric_data(
             Namespace="PermissionProbe", MetricData=[{"MetricName": KEY, "Value": 0}])),
        ("deny", "kms:GenerateDataKey", "use the key directly, not through a service", _direct_kms),
    ],
    "process": [
        ("allow", "s3:GetObject", "read a raw page (control)", _raw_page),
        ("deny", "s3:PutObject", "write to the raw zone", _write_lake("raw")),
        ("deny", "s3:GetObject", "read the replay bucket", _replay_manifest),
        ("deny", "dynamodb:GetItem", "read the run state",
         lambda c, e: c("dynamodb").get_item(TableName=os.environ["META_TABLE"],
                                             Key={"pk": {"S": "cursor"}, "sk": {"S": "TrafficSpeedBands"}})),
        ("deny", "dynamodb:DeleteItem", "delete a speed reading",
         lambda c, e: c("dynamodb").delete_item(TableName=os.environ["SPEEDS_TABLE"],
                                                Key={"link_id": {"S": KEY}, "captured_at": {"S": KEY}})),
        ("deny", "sqs:SendMessage", "put a message on the page queue", _send),
        ("deny", "kms:GenerateDataKey", "use the key directly, not through a service", _direct_kms),
    ],
}


def reason(message):
    """Which kind of policy AWS says refused the call, without the ARNs."""
    m = re.search(r"no [a-z-]+ policy allows|explicit deny in an? [a-z-]+ policy", message or "")
    return m.group(0) if m else None


def refused_action(message):
    """The action in "... is not authorized to perform: s3:GetObject on resource ..."."""
    m = re.search(r"not authorized to perform:?\s+([a-z0-9-]+:[A-Za-z]+)", message or "")
    return m.group(1) if m else None


def attempt(expect, action, call, clients, event):
    """allowed, refused, or what else happened. Refused needs an access-denied
    code (a missing table or a time-out proves nothing about permissions) and
    the right action in the message (SQS writes it in lower case)."""
    named = None
    try:
        call(clients, event)
        outcome, code, why = "allowed", None, None
    except Exception as exc:
        err = (getattr(exc, "response", None) or {}).get("Error", {})
        code, why = err.get("Code") or type(exc).__name__, reason(err.get("Message"))
        named = refused_action(err.get("Message"))
        if code not in REFUSED:
            outcome = "error"
        elif (named or "").lower() == action.lower():
            outcome = "refused"
        else:
            outcome = "refused for another reason" if named else "refused, action not named"
    return {"outcome": outcome, "code": code, "reason": why, "refused_action": named,
            "ok": outcome == {"allow": "allowed", "deny": "refused"}[expect]}


def run(role, event, clients=boto3.client):
    return [{"role": role, "expect": expect, "action": action, "what": what,
             **attempt(expect, action, call, clients, event)}
            for expect, action, what, call in CHECKS[role]]


def handler(event, context):
    results = run(os.environ["PROBE_ROLE"], event)
    print(json.dumps({"event": "permission_probe", "results": results}))
    return {"results": results}
