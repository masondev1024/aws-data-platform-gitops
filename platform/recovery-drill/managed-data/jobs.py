"""Build and stage bounded EMR Serverless jobs. No Spark runtime is packaged."""

import argparse
import base64
import json
import os
from pathlib import Path
import re
import shlex
import tempfile
from urllib.request import urlopen
from zipfile import ZipFile

from botocore.exceptions import ClientError

from contract import ARMS, SHA, digest, parse_json, require, validate_bounds
from managed_runtime import validate_bootstrap

HERE = Path(__file__).resolve().parent
PINS = json.loads((HERE / "jars.lock.json").read_text())
ICEBERG = "/usr/share/aws/iceberg/lib/iceberg-spark3-runtime.jar"


def fetch_jars(directory):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    for pin in PINS:
        dest = directory / pin["name"]
        if dest.exists():
            require(digest(dest.read_bytes()) == pin["sha256"], "existing JAR digest differs: " + dest.name)
            continue
        with urlopen(pin["url"], timeout=60) as response:
            data = response.read()
        require(digest(data) == pin["sha256"], "downloaded JAR digest differs: " + dest.name)
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as f:
            f.write(data)
        os.replace(f.name, dest)
    return {"jars": len(PINS)}


def stage(s3, bucket, key, account, data):
    sha = digest(data)
    checksum = base64.b64encode(bytes.fromhex(sha)).decode()
    loc = dict(Bucket=bucket, Key=key, ExpectedBucketOwner=account)
    try:
        s3.put_object(**loc, Body=data, IfNoneMatch="*", ChecksumSHA256=checksum)
    except ClientError as exc:
        if exc.response["ResponseMetadata"]["HTTPStatusCode"] != 412:
            raise
        old = s3.head_object(**loc, ChecksumMode="ENABLED")
        require(old.get("ChecksumSHA256") == checksum and old["ContentLength"] == len(data),
                "immutable object has different bytes")
    return {"uri": f"s3://{bucket}/{key}", "sha256": sha}


def sink_args(args, out):
    argv = parse_json(args.args_json)
    require(isinstance(argv, list) and all(isinstance(v, str) for v in argv), "expected JSON argument list")
    cli = argparse.ArgumentParser(allow_abbrev=False, add_help=False)
    for key in ("engine", "action", "session-id", "run-id", "arm", "offsets-json"):
        cli.add_argument("--"+key, required=True)
    cli.add_argument("--fault-after-commit", action="store_true")
    for key in ("phase", "snapshot-id", "manifest", "manifest-sha256"):
        cli.add_argument("--"+key)
    options = [v.split("=")[0] for v in argv if v.startswith("--")]
    require(len(set(options)) == len(options), "duplicate sink argument")
    job = cli.parse_args(argv)
    require(job.engine == "managed" and (job.session_id, job.run_id, job.arm) ==
            (args.session_id, out["RunId"], ARMS[args.lane]), "sink identity mismatch")
    validate_bounds(parse_json(job.offsets_json))
    checks = [job.phase, job.snapshot_id, job.manifest, job.manifest_sha256]
    if job.action == "ingest":
        require(all(x is None for x in checks), "ingest received a readback argument")
    else:
        require(job.action == "readback" and all(checks) and not job.fault_after_commit and
                job.phase in ("post_commit", "post_replay") and re.fullmatch(r"[1-9][0-9]*", job.snapshot_id)
                and re.fullmatch(SHA, job.manifest_sha256)
                and job.manifest == out["Prefix"+args.lane]+"manifest/source.jsonl", "invalid readback inputs")
    return job, argv


def staged_job_files(s3, out, args):
    bucket = out["BucketName"]
    prefix = out["SessionPrefix"] + out["RunId"] + "/" + ARMS[args.lane] + "/artifacts/"
    require(args.entry.name == "raffle_checkpoint_drill.py" and
            re.fullmatch(r"[a-zA-Z0-9_-]+\.zip", args.py_file.name), "expected sink entry and helper ZIP")
    with ZipFile(args.py_file) as archive:
        names = archive.namelist()
        require(names and len(names) == len(set(names)) and all(
            re.fullmatch(r"(?:lakehouse/)?[a-zA-Z_][a-zA-Z_0-9]*\.py", name) and
            name not in ("managed_runtime.py", "pyspark.py", "py4j.py") for name in names),
            "expected pure Python sink helpers")
    def upload(path, pinned=None):
        data = path.read_bytes()
        sha = digest(data)
        require(pinned is None or pinned == sha, "JAR differs from lock: " + path.name)
        return stage(s3, bucket, prefix + sha + "/" + path.name, args.account, data)["uri"]

    jars = [upload(args.jars_dir / pin["name"], pin["sha256"]) for pin in PINS]
    return upload(args.entry), [upload(args.py_file), upload(HERE/"managed_runtime.py")], jars


def build_job(args, out, action, argv, bootstrap, files):
    entry, helpers, jars = files
    lane = args.lane
    catalog = "drill_" + lane.lower()
    prefix = out["Prefix"+lane]
    conf = {
        "spark.drill.session": args.session_id, "spark.drill.runId": out["RunId"],
        "spark.drill.arm": ARMS[lane], "spark.drill.topic": out["Topic"+lane],
        "spark.drill.database": out["Database"+lane], "spark.drill.catalog": catalog,
        "spark.drill.prefix": prefix, "spark.drill.bootstrap": validate_bootstrap(bootstrap),
        "spark.emr-serverless.driverEnv.JAVA_HOME": "/usr/lib/jvm/java-17-amazon-corretto.x86_64/",
        "spark.executorEnv.JAVA_HOME": "/usr/lib/jvm/java-17-amazon-corretto.x86_64/",
        "spark.jars": ",".join([ICEBERG, *jars]),
        "spark.sql.extensions": "org.apache.iceberg.spark.extensions.IcebergSparkSessionExtensions",
        "spark.sql.catalog."+catalog: "org.apache.iceberg.spark.SparkCatalog",
        f"spark.sql.catalog.{catalog}.catalog-impl": "org.apache.iceberg.aws.glue.GlueCatalog",
        f"spark.sql.catalog.{catalog}.io-impl": "org.apache.iceberg.aws.s3.S3FileIO",
        f"spark.sql.catalog.{catalog}.warehouse": prefix+"warehouse/",
        "spark.sql.session.timeZone": "UTC", "spark.sql.shuffle.partitions": "8",
        "spark.dynamicAllocation.enabled": "false", "spark.executor.instances": "1",
        "spark.driver.cores": "2", "spark.executor.cores": "2", "spark.driver.memory": "6g",
        "spark.executor.memory": "6g", "spark.driver.memoryOverhead": "2g", "spark.executor.memoryOverhead": "2g",
    }
    params = ["--py-files", ",".join(helpers)]
    for k, v in conf.items():
        params.extend(("--conf", f"{k}={v}"))
    require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}", args.run_key), "invalid run key")
    # Each logical submission gets one token, even across a lost StartJobRun response.
    token = digest(json.dumps([args.stack_id, lane, args.run_key]).encode())
    return dict(applicationId=out["ApplicationId"], clientToken=token,
                name=f"raffle-{lane}-{args.run_key}", mode="BATCH", executionTimeoutMinutes=20,
                tags={"Project": "eks-kafka-recovery-drill", "Component": "managed-data",
                      "Session": args.session_id, "Approval": args.approval_id},
                retryPolicy={"maxAttempts": 1},
                executionRoleArn=out[("SparkRole" if action=="ingest" else "ReadbackRole")+lane+"Arn"],
                jobDriver={"sparkSubmit": {"entryPoint": entry, "entryPointArguments": argv,
                                           "sparkSubmitParameters": shlex.join(params)}},
                configurationOverrides={"monitoringConfiguration": {
                    "managedPersistenceMonitoringConfiguration": {"enabled": False},
                    "s3MonitoringConfiguration": {"logUri": prefix+"logs/"}}})


def submit(aws, out, args):
    job, argv = sink_args(args, out)
    bootstrap = aws.client("kafka").get_bootstrap_brokers(ClusterArn=out["ClusterArn"])["BootstrapBrokerStringSaslIam"]
    validate_bootstrap(bootstrap)
    files = staged_job_files(aws.client("s3"), out, args)
    request = build_job(args, out, job.action, argv, bootstrap, files)
    result = aws.client("emr-serverless").start_job_run(**request)
    return {"jobRunId": result["jobRunId"], "clientToken": request["clientToken"], "applicationId": out["ApplicationId"]}
