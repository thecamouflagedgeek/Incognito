"""Run from backend with python -m scripts.issue_invite after checking employee eligibility.

Deliver the displayed bearer credential privately. Never pipe it to logs.
"""
import os
import sys

from app.chain.zk_repo import PostgresZkRepository


if __name__ == "__main__":
    if not sys.stdout.isatty():
        raise SystemExit("Use a private interactive terminal.")
    print(PostgresZkRepository(os.environ["DATABASE_URL"]).issue_invite(int(os.environ["SEMAPHORE_GROUP_ID"])))
