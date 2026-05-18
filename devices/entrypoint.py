# project/devices/entrypoint.py
"""
Entrypoint for all devices, configure logging, add route to gateway, build device with factory.py and start
"""

import json
import logging
import os
import sys
import subprocess

from devices.base.factory import build_device

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s: %(message)s")
logger = logging.getLogger("entrypoint")


def load_json_env(name: str) -> dict | None:
    """ read an environment variable and parse it as json"""
    raw_value = os.getenv(name)
    if raw_value is None:
        return None
    
    try:
        return json.loads(raw_value)
    except json.JSONDecodeError as e:
        raise ValueError(f"Malformed JSON in {name}: {e}") from e

def add_route() -> None:
    """add router as default gateway"""
    result = subprocess.run(
        ["ip", "route", "add", "172.20.0.0/24", "via", "192.168.10.5"],
        capture_output=True, text=True, check=False,
    )
    if result.returncode == 0:
        logger.info("[Route] Added 172.20.0.0/24 via 192.168.10.5")
    elif "File exists" in result.stderr:
        logger.info("[Route] 172.20.0.0/24 already exists")
    else:
        logger.warning(f"[Route] failed: {result.stderr}")


def derive_mqtt_topics(protocol: dict, device_id: str) -> None:
    prefix = protocol.get("mqtt_topic_prefix")
    if prefix:
        protocol["state_topic"] = f"{prefix}/{device_id}/state"
        protocol["cmd_topic"]   = f"{prefix}/{device_id}/cmd"


def main() -> None:
    try:
        add_route()

        device_id      = os.environ["DEVICE_ID"]
        base_class     = os.environ["BASE_CLASS"]
        capabilities   = [c for c in os.getenv("CAPABILITIES", "").split(",")]
        schema         = load_json_env("SCHEMA_JSON")
        protocol = load_json_env("PROTOCOL_JSON")
        if protocol is None:
            raise ValueError("PROTOCOL_JSON environment variable is required")

        derive_mqtt_topics(protocol, device_id)

        logger.info(f"Building {device_id} (base={base_class}, capabilities={capabilities})")
        device = build_device(device_id, base_class, capabilities, protocol, schema)
        device.run()

    except KeyError as e:
        logger.error(f"Missing env var: {e}"); sys.exit(1)
    except ValueError as e:
        logger.error(f"Config error: {e}"); sys.exit(1)
    except Exception as e:
        logger.exception(f"Unexpected error: {e}"); sys.exit(1)


if __name__ == "__main__":
    main()