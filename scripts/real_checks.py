"""What a real account enforces and LocalStack community does not: refusals.

    permissions  each Lambda role, acting as itself, is refused what its
                 policy leaves out (infra/probe/probe.py)
    tls          the same signed request works over HTTPS and is refused over
                 plain HTTP, for each bucket
    gateway      an unknown route is answered by API Gateway itself, with the
                 configured security headers
    kms          objects and log groups really carry the stack's key

Every check has a control that must succeed, so "nothing works" does not pass
for "everything is refused".

Usage: python scripts/real_checks.py     (after deploy and load; exit 1 on any failure)
"""
import base64
import json
import pathlib
import sys

import boto3
import requests
from botocore.exceptions import ClientError

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import real_common as rc  # noqa: E402

GATEWAY_HEADERS = {"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store",
                   "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
                   "Cross-Origin-Resource-Policy": "same-origin"}


def ciphertext(key, kms):
    """A few bytes encrypted with the stack's key, for the probe to try to
    decrypt. Decrypting them here is the control: the bytes and the key are good."""
    blob = kms.encrypt(KeyId=key, Plaintext=b"permission-probe")["CiphertextBlob"]
    if kms.decrypt(KeyId=key, CiphertextBlob=blob)["Plaintext"] != b"permission-probe":
        raise RuntimeError("the stack's key does not decrypt what it encrypted")
    return base64.b64encode(blob).decode()


def permissions(out, lam, event):
    results = []
    for role, name in sorted(out["probes"].items()):
        r = lam.invoke(FunctionName=name, Payload=json.dumps(event).encode())
        body = json.loads(r["Payload"].read())
        if "FunctionError" in r:
            results.append({"role": role, "what": "probe did not run", "ok": False,
                            "code": body.get("errorType"), "outcome": "error"})
            continue
        results += body["results"]
    return results


def _list(client, bucket):
    """allowed, refused, or the error code."""
    try:
        client.list_objects_v2(Bucket=bucket, MaxKeys=1)
        return "allowed", None
    except ClientError as exc:
        code = exc.response["Error"]["Code"]
        msg = exc.response["Error"].get("Message", "")
        why = "explicit deny in a resource-based policy" if "explicit deny in a resource-based policy" in msg else None
        return ("refused" if code == "AccessDenied" else code), why


def tls(out, https, http):
    """https and http are S3 clients with the same credentials; only the scheme
    differs. An unsigned request would be refused either way, so it would prove
    nothing about the TLS-only policy."""
    results = []
    for name in ("replay_bucket", "lake_bucket", "logs_bucket"):
        over_https, _ = _list(https, out[name])
        over_http, why = _list(http, out[name])
        results.append({"what": f"{name.replace('_bucket', '')} bucket, signed list request", "https": over_https,
                        "http": over_http, "reason": why, "ok": (over_https, over_http) == ("allowed", "refused")})
    return results


def gateway(base, csp, get=requests.get, post=requests.post):
    want = {**GATEWAY_HEADERS, "Content-Security-Policy": csp}
    results = []
    for what, r in (("GET on a route that does not exist", get(f"{base}/v1/admin", timeout=30)),
                    ("POST on a read-only route", post(f"{base}/health", timeout=30))):
        wrong = {h: r.headers.get(h) for h, v in want.items() if r.headers.get(h) != v}
        results.append({"what": what, "status": r.status_code, "headers_wrong_or_missing": wrong,
                        "ok": r.status_code == 403 and not wrong})
    r = get(f"{base}/health", timeout=30)
    results.append({"what": "GET /health (control)", "status": r.status_code, "ok": r.status_code == 200})
    return results


def kms(out, s3, logs, raw_key):
    key = out["kms_key_arn"]
    h = s3.head_object(Bucket=out["lake_bucket"], Key=raw_key)
    results = [{"what": "raw page encrypted with the stack's key",
                "ok": h.get("ServerSideEncryption") == "aws:kms" and h.get("SSEKMSKeyId") == key}]
    for fn in out["functions"].values():
        name = f"/aws/lambda/{fn}"
        groups = [g for g in logs.describe_log_groups(logGroupNamePrefix=name)["logGroups"] if g["logGroupName"] == name]
        results.append({"what": f"log group {name} encrypted with the stack's key",
                        "ok": bool(groups) and groups[0].get("kmsKeyId") == key})
    return results


def report(sections):
    bad = 0
    for name, rows in sections.items():
        print(f"\n{name}")
        for r in rows:
            bad += not r["ok"]
            extra = " ".join(f"{k}={r[k]}" for k in ("role", "action", "outcome", "refused_action", "code", "reason", "https", "http", "status")
                             if r.get(k) is not None)
            print(f"  {'ok ' if r['ok'] else 'BAD'} {r['what']}  {extra}")
    print(f"\n{sum(map(len, sections.values()))} checks, {bad} failed")
    return bad


def main():
    out = rc.outputs()
    region = boto3.session.Session().region_name
    raw_key = rc.raw_page_key()
    items = boto3.client("apigateway").get_gateway_response(restApiId=out["api_id"], responseType="DEFAULT_4XX")
    csp = items["responseParameters"]["gatewayresponse.header.Content-Security-Policy"].strip("'")
    sections = {
        "permissions": permissions(out, boto3.client("lambda"), {
            "raw_key": raw_key, "ciphertext": ciphertext(out["kms_key_arn"], boto3.client("kms"))}),
        "tls": tls(out, boto3.client("s3"),
                   boto3.client("s3", endpoint_url=f"http://s3.{region}.amazonaws.com")),
        "gateway": gateway(out["invoke_url"], csp),
        "kms": kms(out, boto3.client("s3"), boto3.client("logs"), raw_key),
    }
    rc.save("checks", sections)
    return 1 if report(sections) else 0


if __name__ == "__main__":
    sys.exit(main())
