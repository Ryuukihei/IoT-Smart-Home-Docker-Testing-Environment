# project/infrastructure/cloud/entrypoint.py
"""try to mimic rfc 9019, sending a manifest with update info and hash of the artifact/script thats send in the update"""

import hashlib
import base64
import json
import logging
import os
import ssl
import threading
import time
from functools import wraps
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from flask import Flask, jsonify, request
from werkzeug.serving import make_server

logging.basicConfig(level=logging.INFO, format="%(asctime)s [cloud] %(levelname)s: %(message)s")
logger = logging.getLogger("cloud")

app = Flask(__name__)


TLS_CERT = "/app/certs/cloud.crt"
TLS_KEY = "/app/certs/cloud.key"
TLS_ENABLED = os.getenv("CLOUD_TLS", "true") == "true"
AUTH_ENABLED = os.getenv("CLOUD_AUTH", "true") == "true"
API_TOKEN = os.getenv("CLOUD_API_TOKEN", "")
PRIVATE_KEY_PATH = "/app/certs/cloud_ed25519.pem"
PORT = 9443 if TLS_ENABLED else 9000
RELEASE_INTERVAL = 60

_state_lock = threading.Lock()

firmware_state = {
    "version": "2.0",
    "artifacts": {} # each device type should have their own artifact so one attack does not immediately affect all devices of the same type
}


def _load_private_key() -> Ed25519PrivateKey:
    """load private key to sign manifests, public key is copied into device container at build time"""
    if not os.path.exists(PRIVATE_KEY_PATH):
        logger.error(f"[Keys] no key found")
        raise FileNotFoundError(PRIVATE_KEY_PATH)

    with open(PRIVATE_KEY_PATH, "rb") as f:
        key = load_pem_private_key(f.read(), password=None)

    # Type "PrivateKeyTypes" is not assignable to return type "Ed25519PrivateKey"   Type "PrivateKeyTypes" is not assignable to type "Ed25519PrivateKey"     "DHPrivateKey" is not assignable to "Ed25519PrivateKey"
    if not isinstance(key, Ed25519PrivateKey):
        raise TypeError(f"[Keys] expected Ed25519 private key, got {type(key).__name__}")

    logger.info(f"[Keys] loaded private key from {PRIVATE_KEY_PATH}")
    return key

SIGNING_KEY = _load_private_key()


# artifact and manifest building

def build_artifact(version: str, device_type: str) -> bytes:
    script = f"""\
#!/usr/bin/env python3
# {device_type} update script
# device executes this after download and verification
import sys
print('flashed to {version}')
sys.exit(0)
"""
    return script.encode()

# in case auto_release updates during access we gotta make it atomic, then each function just takes whats necessary
def get_state(device_type: str) -> tuple[str, bytes]:
    with _state_lock:
        version = firmware_state["version"]
        if device_type not in firmware_state["artifacts"]:
            firmware_state["artifacts"][device_type] = build_artifact(version, device_type)
        artifact = firmware_state["artifacts"][device_type]
    return version, artifact



def generate_manifest(device_type: str) -> dict[str, Any]:
    """generate a firmware manifest we can recalculate it in the device. the manifest is signed with the private key and base64url encoded"""
    version, artifact = get_state(device_type)
    checksum = hashlib.sha256(artifact).hexdigest()
    scheme = "https" if TLS_ENABLED else "http"
    
    manifest_to_sign = {
        "version":         version,
        "sha256":          checksum,
        "artifact_url":    f"{scheme}://172.20.0.3:{PORT}/firmware/{device_type}/artifact"
    }
    
    canonical = json.dumps(manifest_to_sign, sort_keys=True, separators=(",", ":")).encode() # make field order the same
    raw_sig   = SIGNING_KEY.sign(canonical)
    
    return {
        "version":         version,
        "sha256":          checksum,
        "signature":       base64.b64encode(raw_sig).decode("ascii"),
        "artifact_url":    f"{scheme}://172.20.0.3:{PORT}/firmware/{device_type}/artifact",
    }
    
    

def _auto_release_loop():
    """regularily increase update version, so there is something to observe in the testbed"""
    while True:
        time.sleep(RELEASE_INTERVAL)
        with _state_lock:
            major, minor = firmware_state["version"].split(".")
            firmware_state["version"] = f"{major}.{int(minor) + 1}"
            firmware_state["artifacts"] = {} # invalidate old artifact versions, so that get_state rebuilds accordingly
            version = firmware_state["version"]
        
        logger.info(f"[Auto-release] new firmware available: v{version}")

if RELEASE_INTERVAL > 0:
    t = threading.Thread(target=_auto_release_loop, daemon=True)
    t.start()


# wrapper and routes

def require_auth(f):
    """enforce bearer token auth when CLOUD_AUTH_ENABLED=true"""
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not AUTH_ENABLED:
            return f(*args, **kwargs)
        token = request.headers.get("Authorization", "")
        if token != f"Bearer {API_TOKEN}":
            return jsonify(error="Unauthorized"), 401
        return f(*args, **kwargs)
    return wrapper

@app.route("/firmware/<device_type>/manifest", methods=["GET"])
@require_auth
def get_firmware_manifest(device_type: str):
    """send manifest with signature, hash, version and url for the device to validate"""
    logger.info(f"[OTA] manifest request from {request.remote_addr} for type={device_type!r}")
    manifest = generate_manifest(device_type)
    logger.info(f"[OTA] serving manifest version={manifest['version']}")
    return jsonify(manifest), 200

@app.route("/firmware/<device_type>/artifact", methods=["GET"])
@require_auth
def get_firmware_artifact(device_type: str):
    """endpoint where the actual artifact would be delivered, but since our devices do not run any real firmware we send a python script"""
    logger.info(f"[OTA] artifact request from {request.remote_addr} for type={device_type!r}")
    _, artifact = get_state(device_type)
    return artifact, 200, {"Content-Type": "application/octet-stream", "Content-Length": str(len(artifact))}

@app.route("/telemetry", methods=["POST"])
@require_auth
def receive_telemetry():
    """receive data dump from the device and log it"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="Empty or non JSON payload"), 400

    device_id = data.get("device_id", "unknown")
    logger.info(f"[Telemetry] from {device_id}: {json.dumps(data)}")
    return jsonify(status="received"), 200


def build_server(port: int) -> Any:
    """create wsgi server"""
    server = make_server("0.0.0.0", port, app, threaded=True)

    if TLS_ENABLED:
        if not (os.path.exists(TLS_CERT) and os.path.exists(TLS_KEY)):
            logger.error(f"[TLS] CLOUD_TLS_ENABLED=true but cert/key not found: {TLS_CERT}, {TLS_KEY}")
            logger.error("[TLS] falling back to plaintext HTTP")
        else:
            try:
                ssl_context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
                ssl_context.load_cert_chain(TLS_CERT, TLS_KEY)
                server.socket = ssl_context.wrap_socket(server.socket, server_side=True)
                logger.info(f"[TLS] HTTPS enabled")
            except Exception as exc:
                logger.error(f"[TLS] failed to load certs: {exc}, falling back to HTTP")

    return server

def main():
    proto = "HTTPS" if TLS_ENABLED else "HTTP"
    logger.info(f"Starting cloud service [{proto}] on 0.0.0.0:{PORT}")
    logger.info(f"auth={AUTH_ENABLED}  tls={TLS_ENABLED}")

    server = build_server(PORT)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Shutting down")
        server.shutdown()


if __name__ == "__main__":
    main()
