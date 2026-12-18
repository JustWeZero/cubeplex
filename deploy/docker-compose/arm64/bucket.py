"""Provision the installation bucket before allowing backend startup."""

from pathlib import Path

import boto3
import yaml
from botocore.exceptions import ClientError

credentials = yaml.safe_load(Path("/settings/config.production.secrets.yaml").read_bytes())
store = credentials["production"]["objectstore"]
local = yaml.safe_load(Path("/settings/config.production.local.yaml").read_bytes())
settings = local["production"]["objectstore"]
client = boto3.client(
    "s3",
    endpoint_url=settings["endpoint"],
    region_name=settings["region"],
    aws_access_key_id=store["access_key"],
    aws_secret_access_key=store["access_secret"],
)
try:
    client.head_bucket(Bucket=settings["bucket"])
except ClientError as exc:
    if exc.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
        raise
    client.create_bucket(Bucket=settings["bucket"])
