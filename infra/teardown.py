#!/usr/bin/env python3
"""Delete every resource tagged Project=sleepwake: both instances (and their disks),
the Elastic IP, both security groups, both IAM roles/profiles, and the S3 bucket.

  python3 infra/teardown.py --yes

Save trial CSVs, logs and screenshots first (see README "Before teardown").
"""

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sleepwake_aws as core  # noqa: E402
from deploy import aws  # noqa: E402

if __name__ == "__main__":
    if "--yes" not in sys.argv:
        raise SystemExit("This deletes the world permanently. Re-run with --yes to confirm.")
    asyncio.run(core.teardown(aws))
