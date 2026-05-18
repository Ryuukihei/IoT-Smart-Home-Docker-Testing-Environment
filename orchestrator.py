import argparse
import base64
import hashlib
import hmac
import json
import subprocess
import time
from pathlib import Path
from typing import Any
import yaml

PROJECT_ROOT = Path(__file__).resolve().parent
CONFIG_DIR   = PROJECT_ROOT / "config"
KEY         = b"iot_project_key"
MQTT_USERS = {"mqtt-broker": "mqtt-devices", "hub": "hub", "admin": "admin"}


def load_yaml(path: Path) -> Any:
    with path.open(encoding="utf-8") as f:
        return yaml.safe_load(f)

def run_cmd(cmd: list[str]) -> None:
    subprocess.run(cmd, check=True)

def derive_token(scenario: str, entity: str) -> str:
    msg    = f"{scenario}:{entity}".encode()
    digest = hmac.new(KEY, msg, hashlib.sha256).digest()
    return base64.b64encode(digest).decode()

# automations 

def device_info_map(scenario: dict, device_library: dict) -> dict[str, tuple[list, str]]:
    """extract the capabilities, topics and flags for a device for the automations"""
    info = {}
    for entry in scenario.get("devices", []):
        spec   = device_library["device_types"][entry["type"]]
        caps   = spec.get("capabilities", [])
        prefix = spec.get("protocol", {}).get("mqtt_topic_prefix", "")
        info[entry["id"]] = (caps, prefix)
    
    # {'motion_hall': (['mqtt', 'telnet'], 'home/motion'), 'bulb_living': (['coap', 'http_api'], 'home/bulb'), 'lock_front': (['mqtt', 'http_api', 'ota'], 'home/lock'), 'thermo_living': (['mqtt', 'http_api', 'telemetry'], 'home/thermostat'), 'cam_driveway': (['http_api', 'telemetry', 'ota'], 'home/camera'), 'test_hall': (['coap'], 'home/test_motion'), 'test_light': (['coap'], 'home/test_bulb')}
    return info

def substitute_devices(template: dict, instance_map: dict[str, str]) -> dict:
    """replace device id placeholders"""
    trigger = dict(template["trigger"][0]) # shallow copy
    actions = [dict(a) for a in template["actions"]] 
    
    # template = {"id": "motion_to_light",
    # "trigger": [{"device_id": "${motion_sensor}", "equals": {"motion": True}}],
    # "actions": [{"device_id": "${main_light}", "payload": {"state": "on"}}]}
    # instance_map = {'motion_sensor': 'motion_hall', 'main_light': 'bulb_living'}
    
    # strip {} and then index the dict
    trigger_key = trigger["device_id"].removeprefix("${").removesuffix("}")
    trigger["device_id"] = instance_map[trigger_key]

    # only one trigger but maybe more actions
    for action in actions:
        action_key = action["device_id"].removeprefix("${").removesuffix("}")
        action["device_id"] = instance_map[action_key]

    result = dict(template) # shallow copy
    result["trigger"] = trigger
    result["actions"] = actions
    return result

def expand_automations(templates: list[dict], bindings: list[dict], device_info: dict[str, tuple[list, str]]) -> list[dict]:
    """add extra information to the automations"""
    by_id  = {r["id"]: r for r in templates} 
    # yamls load as list for '-' so create a dict for convenience 
    result = []
    # for each rule e.g "motion_to_light"
    for binding in bindings: 
        # binding = {'rule': 'motion_to_light', 'instances': [{'motion_sensor': 'motion_hall', 'main_light': 'bulb_living'}]}
        rule_name = binding["rule"]
        if rule_name not in by_id:
            raise ValueError(f"Unknown automation rule: {rule_name!r}")
        # we get the items in instances e.g motion_sensor: motion_hall and substitute it in the automation e.g device_id: ${motion_sensor}
        for instance_map in binding.get("instances", [{}]):
            expanded = substitute_devices(by_id[rule_name], instance_map)
            trigger = expanded.get("trigger", {})
            actions = expanded.get("actions", [])
            for node in [trigger] + actions: # only one trigger but more actions, make it a list so we can join them easier
                # node = e.g {'device_id': 'bulb_living', 'payload': {'state': True}}
                did = node.get("device_id") # 'bulb_living'
                if did in device_info:
                    caps, topic_prefix = device_info[did] # (['coap', 'http_api'], 'home/bulb')
                    if "coap" in caps:
                        node["protocol"] = "coap"
                    elif "mqtt" in caps:
                        node["protocol"] = "mqtt"
                        node["topic"]    = f"{topic_prefix}/{did}"
            result.append(expanded)
    return result

# maybe merge with write_compose() into one writing function later
def write_automations(automations: list[dict]) -> str:
    """write the automations to the mount file, mount so the image doesnt get rebuild"""
    out = CONFIG_DIR / "hub-automations.yml"
    with out.open("w", encoding="utf-8") as f:
        yaml.safe_dump({"automations": automations}, f, sort_keys=False)
    return "./" + out.relative_to(PROJECT_ROOT).as_posix()


# compose blocks 

def build_compose(device_library: dict, infrastructure: dict, scenario: dict, scenario_name: str, automations_path: str | None) -> dict:
    overrides = scenario.get("infrastructure_overrides", {})
    build_overrides = scenario.get("build_overrides", {})
    broker_cfg = overrides.get("mqtt-broker", {})
    mqtt_auth = bool(broker_cfg.get("mqtt_auth", True))
    use_default = bool(broker_cfg.get("default_credentials", False))
    cloud_cfg = overrides.get("cloud", {})
    dev_build_profiles = device_library.get("build_profiles", {})

    passwords = ({"mqtt-broker": "admin", "hub": "admin", "admin": "admin"} if use_default else 
                 {entity: derive_token(scenario_name, entity) for entity in MQTT_USERS})
    cloud_token = derive_token(scenario_name, "cloud")

    services = {}

    for name in ("mqtt-broker", "hub", "router", "cloud", "attacker"):
        services[name] = infra_service(name, infrastructure[name], overrides, build_overrides, passwords, mqtt_auth, automations_path, cloud_token)

    for entry in scenario.get("devices", []):
        spec = device_library["device_types"][entry["type"]]
        services[entry["id"]] = device_service(entry, spec, build_overrides, dev_build_profiles, mqtt_auth, passwords, scenario_name, cloud_cfg, cloud_token)

    return {
        "services": services,
        "networks": {
            "iot":      {"driver": "bridge", "ipam": {"config": [{"subnet": "192.168.10.0/24"}]}},
            "internet": {"driver": "bridge", "ipam": {"config": [{"subnet": "172.20.0.0/24"}]}}}}

def base_service(name: str, dockerfile: str, build_profiles: dict, build_overrides: dict, networks: Any) -> dict:
    """common layout both devices and infrastructure have"""
    profile = build_overrides.get(name) or build_overrides.get("devices")
    build_args = build_profiles.get(profile, {}) if profile else {}
    build: dict[str, Any] = {"context": ".", "dockerfile": dockerfile} # typing for pylance
    if build_args:
        build["args"] = build_args

    return {
        "build": build,
        "container_name": name,
        "hostname":       name,
        "networks":       networks,
        "restart":        "unless-stopped",
    }

def infra_service(name: str, spec: dict, overrides: dict, build_overrides: dict, passwords: dict[str, str], mqtt_auth: bool, automations_path: str | None, cloud_token: str) -> dict:

    svc = base_service(name, f"infrastructure/{name}/Dockerfile", spec.get("build_profiles", {}), build_overrides, spec.get("networks", []))
    env = {}

    if name == "mqtt-broker":
        env["MQTT_AUTH"] = "true" if mqtt_auth else "false"
        env["MQTT_ACL"]  = "true" if overrides.get(name, {}).get("mqtt_acl", True) else "false"
        if mqtt_auth:
            env["MQTT_USERNAME"]  = MQTT_USERS["mqtt-broker"]
            env["MQTT_PASSWORD"]  = passwords["mqtt-broker"]
            env["HUB_USERNAME"]   = MQTT_USERS["hub"]
            env["HUB_PASSWORD"]   = passwords["hub"]
            env["ADMIN_USERNAME"] = MQTT_USERS["admin"]
            env["ADMIN_PASSWORD"] = passwords["admin"]
        svc["depends_on"] = ["router"]

    elif name == "hub":
        hub_cfg = overrides.get(name, {})
        env["MQTT_TLS"] = "true" if hub_cfg.get("mqtt_tls", True) else "false"
        if mqtt_auth:
            env["MQTT_USERNAME"] = MQTT_USERS["hub"]
            env["MQTT_PASSWORD"] = passwords["hub"]
        if automations_path:
            svc.setdefault("volumes", []).append(f"{automations_path}:/etc/hub/automations.yml:ro")
        svc["depends_on"] = ["router"]
        svc["networks"] = ["iot"]

    elif name == "attacker":
        position = overrides.get(name, {}).get("position", "internet")
        svc["networks"] = ["iot"] if position == "iot" else {"internet": {"ipv4_address": "172.20.0.4"}}
        svc["cap_add"] = ["NET_ADMIN", "NET_RAW"]

    elif name == "router":
        restrict = overrides.get(name, {}).get("restrict_iot_to_cloud", False)
        env["RESTRICT_IOT_TO_CLOUD"] = "true" if restrict else "false"
        svc["networks"] = {"iot": {"ipv4_address": "192.168.10.5"}, "internet": {"ipv4_address": "172.20.0.2"}}
        svc["cap_add"] = ["NET_ADMIN", "NET_RAW"]
        svc["privileged"] = True

    elif name == "cloud":
        cloud_cfg = overrides.get(name, {})
        tls = bool(cloud_cfg.get("cloud_tls",  False))
        auth = bool(cloud_cfg.get("cloud_auth", False))
        env["CLOUD_TLS"]  = "true" if tls  else "false"
        env["CLOUD_AUTH"] = "true" if auth else "false"
        if auth:
            env["CLOUD_API_TOKEN"] = cloud_token
        svc["networks"] = {"internet": {"ipv4_address": "172.20.0.3"}}

    if env:
        svc["environment"] = env
    return svc

def device_service(entry: dict, spec: dict, build_overrides: dict, build_profiles: dict, mqtt_auth: bool, passwords: dict[str, str], scenario_name: str, cloud_cfg: dict, cloud_token: str) -> dict:

    device_id  = entry["id"]
    base_class = spec["base_class"]
    caps       = spec.get("capabilities", [])
    vuln_flags = entry.get("vulnerability_flags", {})

    svc = base_service(device_id, "devices/base/Dockerfile", build_profiles, build_overrides, ["iot"])
    svc["depends_on"] = ["router"]
    svc["cap_add"]    = ["NET_ADMIN"]

    env: dict[str, str] = {
        "DEVICE_ID":     device_id,
        "BASE_CLASS":    base_class,
        "CAPABILITIES":  ",".join(caps),
        "SCHEMA_JSON":   json.dumps(spec.get("schema", {})),
        "PROTOCOL_JSON": json.dumps(spec.get("protocol", {})),
    }

    for flag, value in vuln_flags.items():
        env[flag.upper()] = str(value).lower()

    if "mqtt" in caps and mqtt_auth:
        env["MQTT_USERNAME"] = MQTT_USERS["mqtt-broker"]
        env["MQTT_PASSWORD"] = passwords["mqtt-broker"]

    if "telemetry" in caps or "ota" in caps:
        tls  = bool(cloud_cfg.get("cloud_tls",  False))
        auth = bool(cloud_cfg.get("cloud_auth", False))
        env["CLOUD_TLS"]     = "true" if tls else "false"
        env["DEVICE_TYPE"]   = entry["type"]
        if auth:
            env["CLOUD_API_TOKEN"] = cloud_token

    if "http_api" in caps and vuln_flags.get("http_auth", True):
        env["API_TOKEN"] = derive_token(scenario_name, device_id)

    svc["environment"] = env
    return svc

def write_compose(compose: dict) -> Path:
    out = PROJECT_ROOT / "docker-compose.yml"
    with out.open("w", encoding="utf-8") as f:
        yaml.safe_dump(compose, f, sort_keys=False)
    return out



def teardown(scenario_name: str) -> None:
    log_dir = PROJECT_ROOT / "logs"
    log_dir.mkdir(exist_ok=True)
    with (log_dir / f"{scenario_name}.log").open("w") as f:
        subprocess.run(["docker", "compose", "logs", "--no-color"], stdout=f, stderr=f, cwd=PROJECT_ROOT)
    print(f"Saved logs/{scenario_name}.log")
    run_cmd(["docker", "compose", "down", "--remove-orphans"])
    for net in ("iot", "internet"):
        subprocess.run(["docker", "network", "rm", net], cwd=PROJECT_ROOT, capture_output=True)

def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("scenario", nargs="?", default="s0.yml", help="Scenario file name inside config/scenarios/")
    scenario_name = parser.parse_args().scenario

    scenario_path = CONFIG_DIR / "scenarios" / scenario_name
    if not scenario_path.exists():
        raise FileNotFoundError(f"Scenario not found: {scenario_path}")
    
    # get all yamls
    scenario = load_yaml(scenario_path)
    device_library = load_yaml(CONFIG_DIR / "device-library.yml")
    infrastructure = load_yaml(CONFIG_DIR / "infrastructure.yml")
    templates = load_yaml(CONFIG_DIR / "automations.yml").get("automations", [])
    
    # add device info to automations and write it to a separate file so we dont always have to rebuild the device if the automations change
    expanded = expand_automations(templates, scenario.get("automations", []), device_info_map(scenario, device_library))
    automations_path = write_automations(expanded)

    # build compose
    compose = build_compose(device_library, infrastructure, scenario, scenario_name, automations_path)
    compose_path = write_compose(compose)
    print(f"Generated: {compose_path}")

    subprocess.run(["docker", "compose", "down", "--remove-orphans"], cwd=PROJECT_ROOT, capture_output=True)
    for net in ("iot", "internet"):
        subprocess.run(["docker", "network", "rm", net], cwd=PROJECT_ROOT, capture_output=True)

    run_cmd(["docker", "compose", "build"])
    run_cmd(["docker", "compose", "up", "-d"])
    print("Running — press ctrl+c to stop")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nStopping...")
        teardown(scenario_name)


if __name__ == "__main__":
    main()