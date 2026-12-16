#!/usr/bin/env python3
"""Authelia OIDC secrets: generate once, copy each client secret to its app.

Run by roles/k3s_apps (tasks/authelia.yml) on the k3s server. Input is a JSON
file (argv[1]):

  {"namespace": "network", "secret": "authelia-oidc",
   "clients": ["argocd", ...],
   "copies": [{"client": "homarr", "namespace": "media", "name": "homarr-oidc",
               "id_key": "oidc-client-id", "secret_key": "oidc-client-secret",
               "labels": {...}}]}

The authelia-oidc Secret holds hmac, jwks_key (RSA 2048, PEM) and per client
client_<id> (the secret the app sends) and client_<id>_hash (pbkdf2-sha512,
the only form Authelia's config reads). Missing keys are added; existing ones
are never regenerated (a new signing key or client secret would log every app
out). Values go to kubectl through files, never argv. Prints JSON:
{"changed": bool, "authelia_changed": bool, "changed_copies": [names]}.
"""
import base64
import hashlib
import json
import os
import secrets
import subprocess
import sys
import tempfile

KUBECTL = ["k3s", "kubectl"]
PBKDF2_ITERATIONS = 310000


def kubectl(*args, stdin=None):
    return subprocess.run(KUBECTL + list(args), input=stdin, capture_output=True,
                          text=True, check=False)


def get_secret(namespace, name):
    res = kubectl("-n", namespace, "get", "secret", name, "-o", "json")
    if res.returncode != 0:
        return None
    data = json.loads(res.stdout).get("data") or {}
    return {k: base64.b64decode(v).decode() for k, v in data.items()}


def apply_secret(namespace, name, data, labels=None):
    manifest = {
        "apiVersion": "v1",
        "kind": "Secret",
        "type": "Opaque",
        "metadata": {"name": name, "namespace": namespace, "labels": labels or {}},
        "data": {k: base64.b64encode(v.encode()).decode() for k, v in data.items()},
    }
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
        os.chmod(fh.name, 0o600)
        json.dump(manifest, fh)
        path = fh.name
    try:
        res = kubectl("apply", "-f", path)
    finally:
        os.unlink(path)
    if res.returncode != 0:
        sys.exit(f"kubectl apply {namespace}/{name} failed: {res.stderr.strip()}")


def pbkdf2_sha512(password):
    """Digest in Authelia's (passlib) format: adapted base64, no padding."""
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha512", password.encode(), salt, PBKDF2_ITERATIONS)

    def ab64(raw):
        return base64.b64encode(raw).decode().rstrip("=").replace("+", ".")

    return f"$pbkdf2-sha512${PBKDF2_ITERATIONS}${ab64(salt)}${ab64(digest)}"


def rsa_key():
    res = subprocess.run(["openssl", "genrsa", "2048"], capture_output=True, text=True,
                         check=True)
    return res.stdout


def main():
    with open(sys.argv[1], encoding="utf-8") as fh:
        spec = json.load(fh)

    current = get_secret(spec["namespace"], spec["secret"]) or {}
    wanted = dict(current)
    if not wanted.get("hmac"):
        wanted["hmac"] = secrets.token_hex(64)
    if not wanted.get("jwks_key"):
        wanted["jwks_key"] = rsa_key()
    for client in spec["clients"]:
        key = f"client_{client}"
        if not wanted.get(key):
            wanted[key] = secrets.token_hex(32)
            wanted[f"{key}_hash"] = pbkdf2_sha512(wanted[key])
        elif not wanted.get(f"{key}_hash"):
            wanted[f"{key}_hash"] = pbkdf2_sha512(wanted[key])

    authelia_changed = wanted != current
    if authelia_changed:
        apply_secret(spec["namespace"], spec["secret"], wanted)

    changed_copies = []
    for copy in spec["copies"]:
        data = {copy["secret_key"]: wanted[f"client_{copy['client']}"]}
        if copy.get("id_key"):
            data[copy["id_key"]] = copy["client"]
        if get_secret(copy["namespace"], copy["name"]) != data:
            apply_secret(copy["namespace"], copy["name"], data, copy.get("labels"))
            changed_copies.append(f"{copy['namespace']}/{copy['name']}")

    print(json.dumps({
        "changed": authelia_changed or bool(changed_copies),
        "authelia_changed": authelia_changed,
        "changed_copies": changed_copies,
    }))


if __name__ == "__main__":
    main()
