# project/devices/base/factory.py

"""
Factory for building classes dynamically via type(). Base class needs to be called after the capabilities because the setup there has no super() and stops the chain

example result:
    class Device(MqttCapable, GenericSensor):
        pass

"""

from typing import Any
from devices.base.basic import BaseDevice, GenericActuator, GenericSensor, GenericSensorActuator
from devices.base.capabilities import MqttCapable, CoapCapable, HttpCapable, TelnetCapable, TelemetryCapable, OtaCapable

# base_class names to python classes
BASE_CLASS_MAP = {
    "GenericSensor": GenericSensor,
    "GenericActuator": GenericActuator,
    "GenericSensorActuator": GenericSensorActuator,
}

# capabilities in yaml to mixin classes
CAPABILITY_MAP = {
    "mqtt": MqttCapable,
    "coap": CoapCapable,
    "http_api": HttpCapable,
    "telnet": TelnetCapable,
    "telemetry": TelemetryCapable,
    "ota": OtaCapable
}

def build_device(
    device_id: str,
    base_class_name: str,
    capability_names: list[str],
    profile: dict[str, Any],
    schema: dict[str, Any] | None = None,
) -> BaseDevice:
    
    try:
        base_class = BASE_CLASS_MAP[base_class_name]
        mixin_classes = [CAPABILITY_MAP[c] for c in capability_names]
    except KeyError as exc:
        raise ValueError(f"Unknown identifier: {exc.args[0]}") from exc

    device_class = type(f"{device_id}_Device", tuple(mixin_classes + [base_class]), {})

    return device_class(device_id, profile, schema)