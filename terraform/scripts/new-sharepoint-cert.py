"""Create the certificate VIRA uses to read SharePoint groups (sharepoint_group_sync.py) and store it in Secrets Manager.

- Makes a new RSA key and a self-signed certificate (valid 2 years).
- Saves only the PUBLIC certificate (.cer) to your Downloads folder: upload it in Entra > App registrations > VIRA-TEST
  > Certificates & secrets > Certificates > Upload certificate.
- Puts the certificate and private key (base64 PEM) into the secret as SHAREPOINT_CERT_PEM. The private key is never
  written to disk or printed. Other keys in the secret are kept.

Usage (signed in with aws login; needs `pip install cryptography`):
  python terraform/scripts/new-sharepoint-cert.py                 # first time
  python terraform/scripts/new-sharepoint-cert.py --replace       # renew (upload the new .cer, then delete the old one)
"""
import argparse
import base64
import datetime
import json
import os
import subprocess
import sys
import tempfile

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

KEY = "SHAREPOINT_CERT_PEM"


def aws(args, profile, region):
    cmd = ["aws", *args, "--region", region, "--output", "text"]
    if profile:
        cmd += ["--profile", profile]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode:
        sys.exit(f"AWS CLI failed ({args[1]}): {r.stderr.strip()[:300]}")
    return r.stdout


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--name", default="VIRA-SharePoint-UAT", help="certificate name (CN)")
    p.add_argument("--secret-id", default="vira/uat/env")
    p.add_argument("--region", default="eu-west-1")
    p.add_argument("--profile", default=os.getenv("AWS_PROFILE"))
    p.add_argument("--days", type=int, default=730)
    p.add_argument("--out", default=os.path.join(os.path.expanduser("~"), "Downloads"))
    p.add_argument("--replace", action="store_true", help=f"overwrite an existing {KEY}")
    a = p.parse_args()

    current = json.loads(aws(["secretsmanager", "get-secret-value", "--secret-id", a.secret_id, "--query", "SecretString"],
                             a.profile, a.region))
    if current.get(KEY) and not a.replace:
        sys.exit(f"{a.secret_id} already has {KEY}. Use --replace to make a new certificate.")

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, a.name)])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(days=a.days))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))

    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()) \
        + cert.public_bytes(serialization.Encoding.PEM)
    current[KEY] = base64.b64encode(pem).decode()

    fd, tmp = tempfile.mkstemp(suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(current, f, separators=(",", ":"))
        version = aws(["secretsmanager", "put-secret-value", "--secret-id", a.secret_id, "--secret-string", f"file://{tmp}",
                       "--query", "VersionId"], a.profile, a.region).strip()
    finally:
        os.remove(tmp)
    current = pem = key = None

    os.makedirs(a.out, exist_ok=True)
    cer = os.path.join(a.out, f"{a.name}.cer")
    with open(cer, "wb") as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM))

    print(f"Saved {KEY} in {a.secret_id} (version {version}).")
    print(f"Public certificate: {cer}")
    print(f"Thumbprint (shown in Entra after upload): {cert.fingerprint(hashes.SHA1()).hex().upper()}")
    print(f"Valid until: {cert.not_valid_after_utc:%Y-%m-%d}")


if __name__ == "__main__":
    main()
