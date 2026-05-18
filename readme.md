# IoT Testbed

A configurable IoT network testbed running in Docker. Define a scenario, pick devices, add automations and run.

**Requirements**
- Docker (with WSL2 engine on Windows)
- Python

**How to start it?**

```bash
python orchestrator.py your_scenario.yml
```

Scenario files live in `config/scenarios/`. Press `Ctrl+C` to stop, all docker compose logs are saved automatically to `logs/`. In the scenario you can decide if you want the attacker container to be on the same network as the devices or outside like the cloud. 

```bash
docker exec -it attacker sh
```


---

## Scenario file

The scenario file is the only file you need to edit for a new testbed run, unless you need different devices or automations. You can find them in `config/scenarios/`. You only have to specify the flags you want to turn on, if you leave them out theyll default to their secure setting. (e.g mqtt_auth defaults to true, you dont have to write that out only if you want to set it to false)

```yaml
name: my_scenario
description: optional description

infrastructure_overrides:
  mqtt-broker:
    mqtt_auth: true             # require username/password for MQTT connections
    mqtt_acl: true              # enforce per-topic access control
    default_credentials: false  # use admin/admin instead of derived passwords
  hub-core:
    mqtt_tls: true              # hub connects to broker over mTLS
  router:
    restrict_iot_to_cloud: true # block IoT devices from reaching the internet directly
  cloud:
    cloud_tls: true        # cloud endpoint uses mTLS
    cloud_auth: true       # cloud endpoint requires a bearer token
  attacker:
    position: internet     # internet or iot

build_overrides:
  mqtt-broker: vulnerable  # or patched
  devices: vulnerable      # applies to all devices, set the libraries to a specific version as defined in the device-library

devices:
  - id: my_sensor          # unique name, used as container name
    type: motion_sensor    # must exist in device-library.yml
    vulnerability_flags:   # flags depend on device capabilities
      # if mqtt capability
      mqtt_tls: true                # connects to broker over mTLS
      # if http_api capability
      http_auth: true               # http api endpoint requires a bearer token
      http_tls: true                # http api endpoint requires tls
      debug_endpoint_exposed: false # http api has a /debug endpoint that dumps state information
      # if ota capability
      ota_verify_signature: true    # checks the signature of the update manifest
      ota_verify_checksum: true     # checks the checksum of the update artifact
      ota_allow_downgrade: false    # checks only if new != old version not > old
      
automations:
  - rule: motion_to_light              # must exist in automations.yml
    instances:
      - motion_sensor: my_sensor       # placeholder: concrete device id
        main_light: my_bulb
```

---

## Adding a device type

Device types are defined in `config/device-library.yml`. Pick an existing one or add your own following this structure:

```yaml
build_profiles:
  patched:
    PAHO_VERSION: "2.1.0"
    FLASK_VERSION: "3.0.3"
  vulnerable:
    PAHO_VERSION: "2.0.0" # > 2.0.0 else no paho.mqtt.enums

device_types:
  motion_sensor:
    base_class: GenericSensor         # GenericSensor, GenericActuator or GenericSensorActuator
    capabilities: [mqtt, http_api]    # mqtt, http_api, coap, telemetry, ota, telnet
    schema:                           # Sensors only have readings, Actuators only have commands, SensorActuators both
      readings:
      motion:
        simulate: random_bool
        probability: 0.05
    protocol:
        mqtt_topic_prefix: home/motion
        publish_interval: 10

  smart_bulb:
    base_class: GenericActuator
    capabilities: [mqtt, http_api]
    schema:
      commands:
      state:
        accept: toggle
        default: false
      brightness:
        accept: range
        range: [0, 100]
    protocol:
        mqtt_topic_prefix: home/bulb
        publish_interval: 30

  thermostat:
    base_class: GenericSensorActuator
    capabilities: [mqtt, http_api, telemetry]
    schema:
        readings:
        temperature:
            simulate: range_walk
            range: [18.0, 26.0]
        commands:
        setpoint:
            accept: range
            range: [10.0, 30.0]
            default: 20.0
    protocol:
        mqtt_topic_prefix: home/thermostat
        publish_interval: 30


  full_example:
    base_class: GenericSensorActuator
    capabilities: [mqtt, http_api, telemetry, ota, telnet]
    schema:
      readings:
        active:                      # random_bool: randomly true or false
            simulate: random_bool
            probability: 0.1
        battery:                     # decrement: counts down over time
            simulate: decrement
            start: 100
            min: 0
            step: 1
        temperature:                 # range_walk: drifts up and down within range
            simulate: range_walk
            range: [18.0, 26.0]
        mode:                        # cycle: loops through fixed values
            simulate: cycle
            values: [idle, heating, cooling]
     commands:
        state:                       # toggle: flips between true and false
            accept: toggle
            default: false
        brightness:                  # range: must be within bounds
            accept: range
            range: [0, 100]
        mode:                        # enum: must be one of the listed values
            accept: enum
            values: [auto, manual, off]
        label:                       # passthrough: accepts any string up to max_length
            accept: passthrough
            max_length: 32
    protocol:
        mqtt_topic_prefix: home/example # mqtt topic prefix of choice
        publish_interval: 30

```


---

## Schema reference

### readings

| simulate | fields |
|---|---|
| `random_bool` | `probability` |
| `decrement` | `start`, `min`, `step` |
| `range_walk` | `range: [low, high]` |
| `cycle` | `values: [a, b, c]` |

### commands

| accept | fields |
|---|---|
| `enum` | `values: [a, b, c]` |
| `range` | `range: [min, max]` |
| `toggle` | `default: true/false` |
| `passthrough` | `max_length` |


---

## Capabilities

- MQTT: The device publishes their sensor data to the set mqtt topic or listens to comands 
- COAP: The device has a /GET with observe or /POST endpoint
- HTTP_API: The device has a /GET or /POST endpoint and maybe /DEBUG
- TELEMETRY: The device sends data dumps to the cloud container, tls depends on the cloud setting
- OTA: The devices polls for updates at the cloud, getting the manifest, checking its signature, getting the update script, checking the checksum and applies it
- TELTNET: Enables an unauthenticated telnet shell

---

## Adding an automation rule

Automation rules are defined in `config/automations.yml`. Use `${placeholder}` for device IDs. The placeholder names are what you reference in the scenarios `instances` block.

```yaml
- id: my_rule
  trigger:
    device_id: ${sensor}
    equals:
      motion: true
  actions:
    - device_id: ${actuator}
      payload:
        state: on
```

Then in your scenario:

```yaml
automations:
  - rule: my_rule
    instances:
      - sensor: my_sensor_id
        actuator: my_actuator_id
```

## Network topology

The network is fixed for now, consisting of two docker bridge networks (iot, internet).
- ROUTER: sits on both networks and routes traffic to the internet network or only to the cloud depending on the flag (192.168.10.5)
- HUB: gets automations and subscribes to the necessary mqtt topics/coap endpoints to listen and sends commands
- BROKER: mosquitto broker all mqtt devices send data to or listen on for commands
- CLOUD: provides ota updates and receives telemetry (172.20.0.3)
- ATTACKER: debian container with attack tools to use as entrypoint (172.20.0.4)
