"""Ephemeral loopback certificates for the gateway and registry fixtures."""

import os
import subprocess


def issue(root):
    def cert(*args):
        subprocess.run(
            ["openssl", *args],
            cwd=root,
            env={**os.environ, "OPENSSL_CONF": os.devnull},
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            timeout=8,
        )

    key = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes"]
    cert(
        "req",
        "-x509",
        *key,
        "-keyout",
        "ca.key",
        "-out",
        "ca.pem",
        "-days",
        "1",
        "-subj",
        "/CN=Fixture CA",
        "-addext",
        "basicConstraints=critical,CA:true",
        "-addext",
        "keyUsage=critical,keyCertSign,cRLSign",
        "-addext",
        "subjectKeyIdentifier=hash",
    )
    for serial, role in enumerate(("gateway", "caller", "other"), start=1):
        cert(
            "req",
            "-new",
            *key,
            "-keyout",
            role + ".key",
            "-out",
            role + ".csr",
            "-subj",
            "/CN=" + role,
        )
        ext = "serverAuth\nsubjectAltName=IP:127.0.0.1" if role == "gateway" else "clientAuth"
        (root / "extensions").write_text(
            "basicConstraints=critical,CA:false\nkeyUsage=critical,digitalSignature\n"
            "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\nextendedKeyUsage="
            + ext
            + "\n"
        )
        cert(
            "x509",
            "-req",
            "-in",
            role + ".csr",
            "-CA",
            "ca.pem",
            "-CAkey",
            "ca.key",
            "-days",
            "1",
            "-set_serial",
            str(serial),
            "-extfile",
            "extensions",
            "-out",
            role + ".pem",
        )
        (root / (role + ".key")).chmod(0o600)
