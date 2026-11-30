#!/usr/bin/env python3
"""Verify the private EKS TLS identity and readyz from the actual kube client."""
import json
import subprocess
import sys


def verify(cluster, connection):
    vpc = cluster["resourcesVpcConfig"]
    ca = cluster["certificateAuthority"]["data"]
    if (vpc["endpointPrivateAccess"] is not True or vpc["endpointPublicAccess"] is not False
            or not ca or connection.get("server") != cluster["endpoint"]
            or connection.get("certificate-authority-data") != ca or connection.get("insecure-skip-tls-verify")
            or connection.get("proxy-url") or connection.get("tls-server-name")):
        raise ValueError("expected the private EKS endpoint, original hostname and exact CA")


if __name__ == "__main__":
    try:
        args = ["kubectl", "--context", sys.argv[1]]
        # Only the cluster stanza is emitted. Kubeconfig user credentials stay in kubectl.
        conn = subprocess.check_output(args + ["config", "view", "--minify", "--raw", "--flatten",
                                               "-o", "jsonpath={.clusters[0].cluster}"], text=True)
        verify(json.load(sys.stdin)["cluster"], json.loads(conn))
        ready = subprocess.check_output(args + ["--request-timeout=10s", "get", "--raw=/readyz"], text=True)
        if ready.strip() != "ok":
            raise ValueError("EKS API is not ready")
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
        sys.exit(f"BLOCKED: {error}")
