"""Spark Kafka data source authentication for the private IAM listener."""

import re


def validate_bootstrap(value):
    endpoints = value.split(",")
    if not endpoints or any(not re.fullmatch(
        r"[a-zA-Z0-9.-]+\.kafka\.ap-northeast-2\.amazonaws\.com:9098", host
    ) for host in endpoints):
        raise ValueError("expected private Seoul MSK IAM endpoints")
    return value


def kafka_options(spark):
    arm = spark.conf.get("spark.drill.arm")
    if arm not in ("baseline", "candidate"):
        raise ValueError("unknown drill arm")
    return {
        "kafka.bootstrap.servers": validate_bootstrap(spark.conf.get("spark.drill.bootstrap")),
        "kafka.security.protocol": "SASL_SSL",
        "kafka.sasl.mechanism": "AWS_MSK_IAM",
        "kafka.sasl.jaas.config": "software.amazon.msk.auth.iam.IAMLoginModule required;",
        "kafka.sasl.client.callback.handler.class": "software.amazon.msk.auth.iam.IAMClientCallbackHandler",
        "groupIdPrefix": "rd-" + arm,
    }
