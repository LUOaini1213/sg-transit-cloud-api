# Live data, on time

A small stack of its own that asks LTA DataMall for live data at fixed times and
keeps the answers. It replaced a collector on GitHub Actions for one week, from 26
December 2026.

**Why.** The jobs on GitHub Actions were planned for every weekday morning from
06:30 to 10:00. GitHub starts scheduled jobs late or drops them. From 16 October to 24
December 2026 (49 weekday mornings) they got 232 of 735 planned snapshots of traffic
speed and 1,492 of 5,145 planned rounds of bus arrivals. Once a job ran, it ran well:
the starting time was the fault, not the code that asks LTA.

**What.** EventBridge Scheduler starts one Lambda function for each slot, with the
planned time as its input. The function stores one file in S3 and then one row in a
DynamoDB table: how late it started, how many rows came, and how many values were the
same as 15 minutes before, because a feed that answers but no longer changes looks
healthy otherwise. Every day at 10:20 a second function compares the plan with the
table, and an alarm watches for missing slots.

- A slot delivered twice is stored once.
- The DataMall key is in SSM Parameter Store as a SecureString, typed in by hand. It is
  not in the code, in Terraform's state or in the logs.
- There is no public address. The schedules carry an end date, so collecting stops by
  itself.
- About US$2 for nine days at list price, most of it for 12 custom metrics.

`planned()` in `handler.py` and the schedules in `main.tf` must mean the same slots; a
test compares them (`tests/unit/test_collector.py`). `run.sh` has the commands. The
result of the week will be added here when it is over.
