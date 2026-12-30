"""The S3-compatible store the gates run, as CI's object-store tests do: its image and keys.
Standard library only, and in this package, since the hosted gate's image holds no other
gate (deploy/fault-proxy/Dockerfile)."""

from __future__ import annotations

S3_IMAGE = "motoserver/moto@sha256:32d7805d8bd4c81db789c4fff2c36f96a8837cbd8e7a3853116b6516b9490dde"
S3_ENV = {
    "AWS_ACCESS_KEY_ID": "test",
    "AWS_SECRET_ACCESS_KEY": "test",
    "AWS_DEFAULT_REGION": "us-east-1",
}
