# project/devices/base/basic.py
from abc import ABC, abstractmethod
import logging
import random
import time
from typing import Any
import threading

class BaseDevice(ABC):
    """root class: lifecycle, state, logging"""
    
    def __init__(
        self,
        device_id: str,
        protocol: dict[str, Any],
        schema: dict[str, Any] | None = None,
    ):
        self.device_id = device_id
        self.protocol = protocol
        self.schema = schema
        self.state: dict[str, Any] = {}
        self.running = False  
        self.logger = logging.getLogger(f"device.{device_id}") 
        self._state_lock = threading.RLock() # needed in http
        
    def setup(self) -> None:
        """hook for subclasses, chain for initialization"""
        return None

    def start(self) -> None:
        self.setup()
        self.running = True

    def stop(self) -> None:
        self.running = False

    def loop_iteration(self) -> None:
        """hook for loop logic"""
        time.sleep(1)

    def log(self, message: str, level: int = logging.INFO) -> None:
        self.logger.log(level, message)

    def run(self) -> None:
        """
        main blocking loop. either for sensors to keep sending data or keep actuators awake for listening and not straight exit when the mixins do not block. shutdown via ctrl c
        """
        self.start()
        try:
            while self.running:
                self.loop_iteration()
        except KeyboardInterrupt:
            self.stop()

class SensorDevice(BaseDevice, ABC):
    """methods for generating the data and publishing that data"""

    @abstractmethod
    def read(self) -> dict[str, Any]:
        pass

    def should_publish(self, reading: dict[str, Any]) -> bool:
        """
        decide whether to publish the new reading. default behavior is that it only publishes if the value stored in self.state["last_published"] is different from this one. override it for different logic e.g. always publish or threshold-based
        """
        return reading != self.state.get("last_published")

    def publish_reading(self, reading: dict[str, Any]) -> None:
        """
        publishes the reading to the channel of whatever capability is called in. gets replaced by mixins publishing logic (mqtt publish, http logic for get requests)
        """
        pass

    def publish_interval(self) -> float:
        return float(self.protocol.get("publish_interval", 20))

    def loop_iteration(self) -> None:
        reading = self.read()
        if self.should_publish(reading):
            with self._state_lock:
                self.state["last_published"] = reading
            self.publish_reading(reading)
        time.sleep(self.publish_interval())


class ActuatorDevice(BaseDevice, ABC):
    """methods for receiving and applying commands"""

    @abstractmethod
    def apply_command(self, command_name: str, value: Any) -> Any:
        """
        get value for a command and process it as necessary
        
        Args:
            command_name: name from schema.commands e.g., "state", "brightness"
            value: the desired value
        
        Returns:
            individual value after applying the command. {"state": "on"} not {"state": "on", "brightness": 75}
        """
        pass

    def confirm_state(self) -> dict[str, Any]:
        """get current state of all commands e.g. {"state": "on", "brightness": 75}"""
        return dict(self.state.get("commands", {}))

    def handle_command(self, command_name: str, value: Any) -> Any:
        """get command and pass it to get processed. aquire lock before updating state."""
        result = self.apply_command(command_name, value)
        with self._state_lock:
            self.state.setdefault("commands", {})[command_name] = result # create commands key if its the first received, sets exactly one state
        return result


class SensorActuatorDevice(SensorDevice, ActuatorDevice):
    """combines sensor and actuator behaviour"""
    pass



class GenericSensor(SensorDevice):
    """
    actual simple sensor device, reads self.schema["readings"] and simulates data per the simulation parameters
    """

    def read(self) -> dict[str, Any]:
        readings = (self.schema or {}).get("readings", {})
        result: dict[str, Any] = {}

        for name, spec in readings.items():
            result[name] = self._simulate_reading(name, spec)

        return result

    def _simulate_reading(self, name: str, spec: dict[str, Any]) -> Any:
        """
        calculate a reading value and store it in state
        Args:
            name: the field name schema.readings.{reading_name} e.g. "motion"
            spec: the simulation rules from schema e.g., {simulate: "random_bool", probability: 0.05}
        
        self.state = {
            "_cache_simulate_reading": {
                "temperature": {"value": 20.0},  
                "battery":     {"value": 98},  
                "mode":        {"index": 1},  
            }
        }
        
        Modes:
            random_bool - True with probability
            decrement   - counts down from start to min by step
            range_walk  - +-0.2 random walk within range
            cycle       - loops through values list
        
        """
        mode = spec.get("simulate")
        runtime = self.state.setdefault("_cache_simulate_reading", {})
        reading_state = runtime.setdefault(name, {})

        if mode == "random_bool":
            return random.random() < float(spec.get("probability", 0.5))

        if mode == "decrement":
            current = reading_state.get("value", spec.get("start", 0))
            reading_state["value"] = max(spec.get("min", 0), current - spec.get("step", 1))
            return reading_state["value"]

        if mode == "range_walk": # 1d random walk
            lo, hi = spec.get("range", [0, 1])
            current = reading_state.get("value", (lo + hi) / 2) # start in the middle
            reading_state["value"] = max(lo, min(hi, current + random.choice([-0.2, 0.2]))) # fluctuate in the range +-0.2
            return reading_state["value"]
        
        if mode == "cycle":
            values = spec.get("values", [])
            if not values:
                return None
            reading_state["index"] = idx = (reading_state.get("index", -1) + 1) % len(values) # mod so it cycles back around
            return values[idx]

        return spec.get("value") 



class GenericActuator(ActuatorDevice):
    """
    actual simple actuator device, gets a command, validates it against the schema conditions and updates self.state["commands"]
    """

    def start(self) -> None:
        """set default value before calling normal start()"""
        commands = (self.schema or {}).get("commands", {})
        self.state["commands"] = {
            name: spec["default"]
            for name, spec in commands.items()
            if "default" in spec
        }
        super().start()

    def apply_command(self, command_name: str, value: Any) -> Any:
        commands = (self.schema or {}).get("commands", {})
        if command_name not in commands:
            raise ValueError(f"Unknown command: {command_name}")

        validated = self._validate_command_value(command_name, value, commands[command_name])

        return validated

    def _validate_command_value(
        self,
        command_name: str,
        value: Any,
        spec: dict[str, Any]
    ) -> Any:
        """
        validate a command value against the schema
        
        Args:
            command_name: the field name e.g., "state", "brightness"
            value: the proposed value
            spec: the command spec from schema
            accepted: the validation types (enum, range, toggle, passthrough)
        
        Rules:
            enum        - value must be in values
            range       - value must be within range
            toggle      - ignores value, flips current bool state
            passthrough - casts to str, checkks max_length
        """
        accepted = spec.get("accept")
        if accepted == "enum":
            allowed_values = spec.get("values", [])
            if value not in allowed_values:
                raise ValueError(f"{command_name} must be one of {allowed_values}")
            return value

        if accepted == "range":
            minimum, maximum = spec.get("range", [0, 0])
            if not (minimum <= value <= maximum):
                raise ValueError(
                    f"{command_name} must be between {minimum} and {maximum}")
            return value

        if accepted == "toggle":
            current = self.state.setdefault("commands", {}).get(
                command_name, bool(spec.get("default", False))
            )
            return not current

        if accepted == "passthrough":
            max_length = spec.get("max_length")
            s = str(value)
            if max_length is not None and len(s) > max_length:
                raise ValueError(
                    f"{command_name} must be at most {max_length} characters")
            return s

        raise ValueError(f"{command_name} has unknown acceptance rule: {accepted!r}")



class GenericSensorActuator(GenericSensor, GenericActuator):
    """combines sensor and actuator"""
    pass

