# project/infrastructure/hub/entrypoint.py
import asyncio
import json
import logging
import os
import sys
import threading
import time
from pathlib import Path

import yaml
import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion
from aiocoap import Code, Context, Message
from aiocoap.error import Error
from aiocoap.error import TimeoutError as COAPTimeoutError

AUTOMATIONS_PATH = Path("/etc/hub/automations.yml") 
MQTT_HOST        = "mqtt-broker"
MQTT_TLS_ENABLED = os.getenv("MQTT_TLS", "true") == "true"
MQTT_PORT        = 8883 if MQTT_TLS_ENABLED else 1883
MQTT_USERNAME    = os.getenv("MQTT_USERNAME")
MQTT_PASSWORD    = os.getenv("MQTT_PASSWORD")

LOG = logging.getLogger("hub")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [hub] %(levelname)s: %(message)s")

# COAP

async def coap_observe(device_id, automations, uri):
    # coap observe based on:
    # https://github.com/chrysn/aiocoap/blob/master/clientGET-observe.py
    # https://github.com/home-assistant-libs/pytradfri/blob/master/pytradfri/api/aiocoap_api.py#L91
    # connect, get first payload then get observation stream
    
    # ERROR: CoAP POST error: [Errno 111] Connection refused (ECONNREFUSED, received through errqueue), device is to slow gotta add a retry loop
    connected = False
    for attempt in range(1, 6):
        wait = min(2 ** attempt, 10)
        try:
            request = Message(code=Code.GET, uri=uri, observe=0)
            observation_request = _coap_client.request(request)
            first_response = await observation_request.response
            connected = True
            LOG.info("CoAP observe connected to %s on %s", device_id, uri)
        except (asyncio.TimeoutError, COAPTimeoutError) as e:
            LOG.warning("CoAP observe timed out for %s: %s", device_id, e)
            LOG.info("CoAP observe retrying %s in %ds", device_id, wait)
            await asyncio.sleep(wait)
            continue
        except Error as e:
            LOG.error("CoAP observe error for %s on %s: %s", device_id, uri, e)
            LOG.info("CoAP observe retrying %s in %ds", device_id, wait)
            await asyncio.sleep(wait)
            continue

        try:
            payload = json.loads(first_response.payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            LOG.warning("CoAP first response decode error for %s: %s", device_id, e)
            continue
        else:
            evaluate_automations(automations, device_id, payload)


        # "Object of type "None" cannot be used as iterable value" so we gotta do a none check
        observation_stream = observation_request.observation
        if observation_stream is None:
            LOG.error("CoAP observation was not established for %s", uri)
            return
        async for notification in observation_stream:
            try:
                payload = json.loads(notification.payload.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as e:
                LOG.warning("CoAP notification decode error for %s: %s", device_id, e)
                continue
            evaluate_automations(automations, device_id, payload)
    
    if not connected:  
        LOG.error("CoAP observe gave up for %s", device_id)

def coap_post(device_id, payload):
    # https://github.com/chrysn/aiocoap/blob/master/clientPUT.py
    uri  = f"coap://{device_id}:5683/cmd"
    body = json.dumps(payload).encode()

    async def _send():
        try:
            response = await _coap_client.request(Message(code=Code.POST, uri=uri, payload=body)).response
            
            LOG.info("CoAP POST to %s succeeded: %s, %s", uri, response.code, response.payload.decode())
        except (asyncio.TimeoutError, COAPTimeoutError) as e:
            LOG.warning("CoAP POST timed out for %s: %s", device_id, e)
        except Error as e:
            LOG.error("CoAP POST error: %s", e)

    asyncio.run_coroutine_threadsafe(_send(), _async_loop)

# automations

def load_automations():
    """load automation rules from the mounted YAML file, returns an empty list if the file does not exist or cannot be parsed"""
    if not AUTOMATIONS_PATH.exists():
        LOG.info("No automations file found at %s, starting with no rules", AUTOMATIONS_PATH)
        return []
    try:
        data = yaml.safe_load(AUTOMATIONS_PATH.read_text(encoding="utf-8")) or []
        return data if isinstance(data, list) else data.get("automations", [])
    except yaml.YAMLError as e:
        LOG.error("Failed to load automations: %s", e)
        return []

def evaluate_automations(automations, device_id, reading):
    """check every automation rule to see if the incoming reading triggers it"""
    if not isinstance(reading, dict):
        return

    for rule in automations:
        trigger = rule.get("trigger", {})

        # skip rules that are watching a different device
        if trigger.get("device_id") != device_id:
            continue

        # check whether the reading matches all expected values in the trigger
        expected_values = trigger.get("equals", {})
        condition_met   = all(reading.get(k) == v for k, v in expected_values.items())

        if condition_met:
            LOG.info("Automation '%s' triggered by device %s", rule.get("id"), device_id)
            run_actions(rule.get("actions", []))

def run_actions(actions):
    """execute a list of actions each action sends a command to a device via either mqtt publish or coap POST"""
    # make single actions also a list so we can loop
    if isinstance(actions, dict):
        actions = [actions]

    for action in actions:
        protocol = action.get("protocol")
        payload  = action.get("payload", {})

        if protocol == "mqtt":
            topic = action.get("topic", "") + "/cmd"
            if topic:
                _mqtt_client.publish(topic, json.dumps(payload))
                LOG.info("MQTT action: published to %s", topic)
            else:
                LOG.warning("MQTT action is missing a topic, skipping")
        else:
            device_id = action.get("device_id")
            if device_id:
                coap_post(device_id, payload)
                LOG.info("CoAP action: posted to %s", device_id)
            else:
                LOG.warning("CoAP action is missing a device_id, skipping")

# MQTT

def on_connect(client, userdata, flags, rc, properties):
    """Callback, subscribes to every mqtt topic that appears as a trigger in the automation rules"""
    if rc != 0:
        LOG.warning("MQTT connection error (rc=%s)", rc)
        return

    LOG.info("Connected to MQTT broker at %s:%s", MQTT_HOST, MQTT_PORT)

    # subscribe to every unique trigger topic across all automation rules
    subscribed = set()
    for rule in userdata["automations"]:
        trigger = rule.get("trigger", {})
        if trigger.get("protocol") == "mqtt":
            topic = trigger.get("topic", "") + "/state"
            if topic and topic not in subscribed:
                client.subscribe(topic)
                subscribed.add(topic)
                LOG.info("Subscribed to MQTT trigger topic: %s", topic)

def on_message(client, userdata, msg):
    """Callback if a message from a topic comes in, parses the payload as JSON and evaluates automation rules"""
    raw = (msg.payload or b"").decode("utf-8", errors="replace").strip()

    try:
        reading = json.loads(raw)
    except json.JSONDecodeError:
        LOG.warning("Malformed JSON payload on topic %s: %s", msg.topic, raw)
        return

    # find the automation rule whose trigger topic matches the incoming message
    for rule in userdata["automations"]:
        trigger = rule.get("trigger", {})
        if trigger.get("protocol") == "mqtt" and (trigger.get("topic") + "/state") == msg.topic:
            evaluate_automations(userdata["automations"], trigger.get("device_id"), reading)
            break 



# setup, could have put it all into main but i thought this was nicer. global variables because id have to pass each function the clients and loop just to pass them along
def setup_mqtt(automations):
    """configure mqtt client and connect to the broker, retry with exponential backoff"""
    global _mqtt_client

    _mqtt_client = mqtt.Client(client_id="hub", callback_api_version=CallbackAPIVersion.VERSION2)
    _mqtt_client.user_data_set({"automations": automations})

    if MQTT_USERNAME and MQTT_PASSWORD:
        _mqtt_client.username_pw_set(MQTT_USERNAME, MQTT_PASSWORD)
    if MQTT_TLS_ENABLED:
        _mqtt_client.tls_set(
            ca_certs="/app/certs/ca.crt",
            certfile="/app/certs/client.crt",
            keyfile="/app/certs/client.key",
        )

    _mqtt_client.on_connect = on_connect
    _mqtt_client.on_message = on_message

    # in case hub is faster then broker
    for attempt in range(1, 6):
        try:
            _mqtt_client.connect(MQTT_HOST, MQTT_PORT, keepalive=60)
            _mqtt_client.loop_start()
            LOG.info("MQTT client ready")
            return
        except OSError: # socket.gaierror
            wait = min(2 ** attempt, 30)
            LOG.info("MQTT connect attempt %d/5 failed, retrying in %ds", attempt, wait)
            time.sleep(wait)

    LOG.error("Could not connect to MQTT broker after all attempts, exiting")
    sys.exit(1)

def setup_coap():
    """Start async loop and coap client context"""
    global _async_loop, _coap_client

    # start event loop on new thread
    _async_loop = asyncio.new_event_loop()
    threading.Thread(target=_async_loop.run_forever, daemon=True).start()
    
    # start client
    _coap_client = asyncio.run_coroutine_threadsafe(Context.create_client_context(), _async_loop).result(10)
    LOG.info("CoAP client ready")

def setup_coap_observers(automations):
    """set up coap observe for every unique device that appears as a trigger"""
    already_observing = set()
    for rule in automations:
        trigger  = rule.get("trigger", {})
        device_id = trigger.get("device_id")
        if trigger.get("protocol") == "coap" and device_id and device_id not in already_observing:
            already_observing.add(device_id)
            uri = f"coap://{device_id}:5683/state"
            asyncio.run_coroutine_threadsafe(coap_observe(device_id, automations, uri), _async_loop)



def main():    
    automations = load_automations()
    LOG.info("Loaded %d automation rules", len(automations))
    
    setup_coap()
    setup_mqtt(automations)
    setup_coap_observers(automations)

    LOG.info("hub ready")

    try:
        while True:
            time.sleep(5)
    except KeyboardInterrupt:
        LOG.info("hub shutting down")
    finally:
        _mqtt_client.loop_stop()
        _mqtt_client.disconnect()
        if _coap_client is not None:
            asyncio.run_coroutine_threadsafe(_coap_client.shutdown(), _async_loop).result(3)
        if _async_loop is not None:
            _async_loop.call_soon_threadsafe(_async_loop.stop)

if __name__ == "__main__":
    main()