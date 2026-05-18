# project/devices/base/capabilities.py

"""
MQTT:
    Calls other mixins with super().setup(). Builds config, defines callback methods, starts background connection loop.
    For sensors: overrides publish_reading(), that the GenericSensor loop calls, does super() in case there are more mixins that use it
    For actuators: subscribes to topic cmd, calls handle_command on callback method

COAP:
    coap is async, so its waiting on input, if methods use sync they would block the whole server. cant have it run on our thread where the device is running their main blocking loop for sending/listening, so we gotta start it on a new one. coroutine_threadsafe bridges our threads
    The Resource classes are coaps way of routes. We use servers for both Sensors and Acutators and let the hub observe the endpoints.
    For sensors: generates the data and saves the last reading and notifies the hub that there is an update, the hub polls the get and then checks with its own automations
    For actuators: have a post endpoint and wait. if a request comes in calls handle_command
    
HTTP:
    /state, /cmd and /debug routes. also runs in its own thread

TELNET:
    just a telnet shell without auth in a subprocess

OTA:
    ota like rfc 9019 kinda
        - get manifest
        - check version, allow downgrad with flag
        - verify signature, skip with flag
        - get update
        - verify checksum, skip with flag
        - run update script and update state

TELEMTRY:
    periodically sends device data to the cloud
"""

import json
import logging
import os
from typing import Any, Optional, TypeVar
import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion
import asyncio
import threading
from aiocoap import Message, Context, Code
from aiocoap import resource as coap_resource
from collections.abc import Coroutine
from devices.base.basic import ActuatorDevice, SensorDevice
from flask import Flask, request, jsonify
from functools import wraps
from werkzeug.serving import make_server
import subprocess
import hashlib
import time
import requests
import base64
import hmac
import ssl
from datetime import datetime, timezone

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from cryptography.exceptions import InvalidSignature
import subprocess, tempfile, os


T = TypeVar("T")

# https://github.com/eclipse-paho/paho.mqtt.python
class MqttCapable:
    """Connects to broker, subscribes to command topic, publishes readings."""

    device_id: str
    state: dict
    logger: logging.Logger
    protocol: dict

    _mqtt_client: Optional[mqtt.Client]
    _mqtt_host: str
    _mqtt_port: int
    
    username = os.getenv("MQTT_USERNAME", "")
    password = os.getenv("MQTT_PASSWORD", "")
    tls = os.getenv("MQTT_TLS", "true") == "true"


    def setup(self) -> None:
        # let the other mixins in the mro go first before setup start, bc we might connect to the broker before the device is fully ready, just initialize dependencies first. 
        super().setup() # type: ignore[misc] 

        client = mqtt.Client(client_id=self.device_id, callback_api_version=CallbackAPIVersion.VERSION2) # give the client a distinct name, session tracker

        # save connection details
        self._mqtt_client = client
        self._mqtt_host   = "mqtt-broker"
        self._mqtt_port   = 1883

        if self.username and self.password:
            client.username_pw_set(self.username, self.password) # mqtt_auth flag

        if self.tls:
            client.tls_set(ca_certs="/app/certs/ca.crt", certfile="/app/certs/client.crt", keyfile="/app/certs/client.key")
            self._mqtt_port = 8883
            self.logger.info("[MQTT] TLS enabled")

        # paho mqtt does the connection in the background and just calls back, we can choose what to do on these callbacks 
        client.on_connect    = self._on_connect
        client.on_disconnect = self._on_disconnect
        client.on_message    = self._on_message

        try:
            client.connect(self._mqtt_host, self._mqtt_port, keepalive=60) # actual connection start
            client.loop_start() # paho background thread that does all the networking
            self.logger.info("[MQTT] connecting to %s:%d", self._mqtt_host, self._mqtt_port)
        except Exception as e:
            self.logger.error("[MQTT] connection error: %s", e)

    def stop(self) -> None:
        super().stop() # type: ignore[misc] 
        
        if self._mqtt_client is not None:
            try:
                self._mqtt_client.disconnect()
            except Exception:
                pass
            try:
                self._mqtt_client.loop_stop()
            except Exception:
                pass


    def publish_reading(self, reading: dict[str, Any]) -> None:
        """override sensors methods, get sensor topic from profile and publish it"""
        
        try:
            super().publish_reading(reading)  # type: ignore[misc]
        except NotImplementedError:
            pass

        if not self.protocol["state_topic"]:
            self.logger.warning("[MQTT] missing state_topic, skipping publish")
            return

        if self._mqtt_client is None:
            self.logger.warning("[MQTT] client not ready, skipping publish")
            return

        payload = json.dumps(reading)
        try:
            msg_info = self._mqtt_client.publish(self.protocol["state_topic"], payload)
            if msg_info.rc != mqtt.MQTT_ERR_SUCCESS:
                self.logger.warning("[MQTT] publish queued but not connected (rc=%d)", msg_info.rc)
            else:
                self.logger.info("[MQTT] %s -> %s: %s", self.device_id, self.protocol["state_topic"], payload)
        except Exception as exc:
            self.logger.error("[MQTT] publish failed: %s", exc)
            
    def _on_connect(self, client, userdata, flags, rc, properties) -> None:
        """get actuator topic from profile, check rc code and subscribe to topic if successful"""
        
        if rc != 0:
            self.logger.warning("[MQTT] connect failed rc=%d", rc.value)
            return

        self.logger.info("[MQTT] connected to %s:%d", self._mqtt_host, self._mqtt_port)

        cmd_topic = self.protocol["cmd_topic"]
        if cmd_topic and isinstance(self, ActuatorDevice): # so genericsensors do not subscribe
            try:
                client.subscribe(cmd_topic)
                self.logger.info("[MQTT] subscribed to %s", cmd_topic)
            except Exception as exc:
                self.logger.error("[MQTT] subscribe failed: %s", exc)

    def _on_disconnect(self, client, userdata, flags, rc, properties) -> None:
        """print error code, rc=0 means a clean disconnect"""
        if rc == 0:
            self.logger.info("[MQTT] disconnected")
        else:
            self.logger.warning("[MQTT] disconnected rc=%d, paho will retry", rc.value)

    def _on_message(self, client, userdata, msg) -> None:
        """get message, if its not json log else call handle_command()"""
        
        payload = (msg.payload or b"").decode("utf-8", errors="replace").strip()
        self.logger.info("[MQTT] msg on %s: %s", msg.topic, payload)

        try:
            parsed = json.loads(payload)
        except json.JSONDecodeError:
            self.logger.error("[MQTT] malformed payload on %s: %s", msg.topic, payload)
            return

        if not isinstance(parsed, dict):
            self.logger.error("[MQTT] expected JSON object on %s got: %s", msg.topic, payload)
            return

        for name, value in parsed.items():
            try:
                self.handle_command(name, value) # type: ignore[misc] 
            except Exception as exc:
                self.logger.error("[MQTT] handle_command(%s) failed: %s", name, exc)


# https://github.com/chrysn/aiocoap/blob/master/server.py
class CoapStateResource(coap_resource.ObservableResource):
    """handles incoming get requests, allows observe. send current state"""

    def __init__(self, device):
        super().__init__()
        self.device = device

    async def render_get(self, request):
        """callback for a get request, send last saved/published state"""
        reading = self.device.state.get("last_published", {})
        payload = json.dumps(reading).encode()
        return Message(code=Code.CONTENT, payload=payload) 

class CoapCommandResource(coap_resource.Resource):
    """handles incoming post requests, parse payload as JSON and call handle_command for each item, like MQTT"""

    def __init__(self, device):
        super().__init__()
        self.device = device

    async def render_post(self, request):
        try:
            data = json.loads(request.payload or b"{}")
        except (json.JSONDecodeError, UnicodeDecodeError):
            return Message(code=Code.BAD_REQUEST, payload=b"invalid json")

        if not isinstance(data, dict):
            return Message(code=Code.BAD_REQUEST, payload=b"expected json object")

        for command, value in data.items():
            try:
                self.device.handle_command(command, value)
            except Exception:
                self.device.logger.exception(f"[CoAP] command {command!r} failed")
        
        confirm = json.dumps(self.device.state.get("commands", {})).encode() # type: ignore[misc] 

        return Message(code=Code.CHANGED, payload=confirm)

class CoapCapable:
    """sets up server and calls hook-ins, runs aiocoap on a dedicated asyncio loop in a background thread. same buildup as the coap client of the hub"""

    logger:       logging.Logger

    _coap_port = 5683
    _coap_loop:   asyncio.AbstractEventLoop
    _coap_server: Context | None
    _state_resource: CoapStateResource | None

    def setup(self) -> None:
        """Start async loop and coap server context with routes per device type"""
        super().setup()  # type: ignore[misc]  # mro chain
        self._state_resource = None  # set to None for Pylance

        # start event loop on new thread
        self._coap_loop   = asyncio.new_event_loop()
        self._coap_thread = threading.Thread(target=self._coap_loop.run_forever, daemon=True)
        self._coap_thread.start()


        # setup and start server
        site = coap_resource.Site()  # router for URLs

        # if sensor create /state endpoint
        if isinstance(self, SensorDevice):
            self._state_resource = CoapStateResource(self)
            site.add_resource(("state",), self._state_resource)

        # if actuator create /cmd endpoint
        if isinstance(self, ActuatorDevice):
            site.add_resource(("cmd",), CoapCommandResource(device=self))

        # start server
        self._coap_server = asyncio.run_coroutine_threadsafe(Context.create_server_context(site, bind=("0.0.0.0", self._coap_port)), self._coap_loop).result(10)
        self.logger.info("[CoAP] server started on port %d", self._coap_port)
        
    def stop(self) -> None:
        """stop both client and server"""
        super().stop()  # type: ignore[misc]

        # shutdown coap server
        if self._coap_server is not None:
            try:
                asyncio.run_coroutine_threadsafe(self._coap_server.shutdown(), self._coap_loop).result(3)
            except Exception as e:
                self.logger.warning("[CoAP] shutdown error: %s", e)

        # stop event loop
        # since we call a non async function stop() on a loop thats on a different thread we use call_soon_threadsafe
        self._coap_loop.call_soon_threadsafe(self._coap_loop.stop) 


    def publish_reading(self, reading: dict) -> None:
        """override sensor method, notify observers"""
        try:
            super().publish_reading(reading)  # type: ignore[misc]
        except NotImplementedError:
            pass

        if self._state_resource is not None:
            self._coap_loop.call_soon_threadsafe(self._state_resource.updated_state)
        else:
            self.logger.warning("[CoAP] state resource not ready, skipping publish")



class HttpCapable:
    """http api with state/cmd/debug, bearer token for auth"""

    device_id: str
    state: dict
    logger: Any
    
    _http_app: Flask | None
    _http_server: Any
    
    tls = os.getenv("HTTP_TLS", "true") == "true"

    def setup(self) -> None:
        super().setup()  # type: ignore[misc]
        
        port = 443 if self.tls else 80

        app = Flask(self.device_id)
        self._http_app = app

        def require_auth(f):
            """enforce bearer token auth when http_auth=true"""
            @wraps(f)
            def wrapper(*args, **kwargs):
                if not os.getenv("HTTP_AUTH", "true") == "true":
                    return f(*args, **kwargs)
                token = request.headers.get("Authorization", "")
                if token != f"Bearer {os.getenv('API_TOKEN')}":
                    return jsonify(error="Unauthorized"), 401
                return f(*args, **kwargs)
            return wrapper

        @app.route("/state", methods=["GET"])
        @require_auth
        def get_state():
           return jsonify(self.confirm_state()), 200 # type: ignore[misc] 

        @app.route("/cmd", methods=["POST"])
        @require_auth
        def post_cmd():
            data = request.get_json(silent=True)
            if not isinstance(data, dict):
                return jsonify(error="Empty or non JSON payload"), 400

            results = {}
            for name, value in data.items():
                try:
                    results[name] = self.handle_command(name, value)  # type: ignore[misc]
                except ValueError as e:
                    return jsonify(error=str(e)), 422
                except Exception as e:
                    self.logger.exception("[HTTP] command execution failed")
                    return jsonify(error="command failed"), 500
            return jsonify(self.confirm_state()), 200 # type: ignore[misc] 

        if os.getenv("DEBUG_ENDPOINT_EXPOSED", "false") == "true":
            @app.route("/debug", methods=["GET"])
            def debug():
                """only created if flag is set, no auth, dumps state"""
                with self._state_lock:  # type: ignore[attr-defined]
                    return jsonify(self.state), 200
            self.logger.warning("[HTTP] /debug endpoint exposed (debug_endpoint_exposed=true)")

        # create wsgi server
        server = make_server("0.0.0.0", port, app, threaded=True)
        
        if self.tls:
            server_cert = "/app/certs/server.crt"
            server_key = "/app/certs/server.key"
            
            if not os.path.exists(server_cert) or not os.path.exists(server_key):
                self.logger.error("[HTTP] tls_mode=true but certs not found: %s, %s", server_cert, server_key)
                self.logger.error("[HTTP] falling back to plaintext HTTP")
            else:
                try:
                    ssl_context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
                    ssl_context.load_cert_chain(server_cert, server_key)
                    server.socket = ssl_context.wrap_socket(server.socket, server_side=True)
                    self.logger.info("[HTTP] HTTPS enabled")
                except Exception as e:
                    self.logger.error("[HTTP] TLS setup failed: %s, falling back to plaintext", e)

        self._http_server = server
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.logger.info("[HTTP] server started on 0.0.0.0:%d", port)

    def stop(self) -> None:
        super().stop()  # type: ignore[misc]
        if self._http_server is not None:
            try:
                self._http_server.shutdown()
            except Exception as exc:
                self.logger.warning("[HTTP] shutdown error: %s", exc)



class TelnetCapable:
    """Exposes an unauthenticated telnet shell"""

    logger: logging.Logger

    _telnet_proc: Optional[subprocess.Popen] = None

    def setup(self) -> None:
        super().setup()  # type: ignore[misc]

        # popen not subprocess so it returns, -F so it runs in the foreground, so that stop can find the process bc popen owns it
        try:
            self._telnet_proc = subprocess.Popen(["/bin/busybox", "telnetd", "-F", "-p", "23", "-l", "/bin/sh"], stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
            self.logger.warning("[Telnet] telnetd started on port 23")
        except FileNotFoundError as exc:
            self.logger.error("[Telnet] busybox/telnetd not found: %s", exc)
        except Exception as exc:
            self.logger.error("[Telnet] failed to start telnetd: %s", exc)

    def stop(self) -> None:
        super().stop()  # type: ignore[misc]

        if self._telnet_proc is not None:
            try:
                self._telnet_proc.terminate()
                self._telnet_proc.wait(timeout=3)
            except Exception:
                try:
                    self._telnet_proc.kill()
                except Exception:
                    pass



# https://stackoverflow.com/questions/33365664/how-to-implement-a-daemon-stoppable-polling-thread-in-python
class OtaCapable:
    """polls the cloud for updates in a background thread. approach for rfc 9019 ota. sets up a thread with the update loop, then gets the manifest, check the manifests version if its higher, then verify its signature with the public key, get the artifact and check its hash with the one send with the manifest, apply update which is a simple python script"""

    # typed stubs so type checkers dont complain about mixin attribute access
    device_id: str
    state: dict
    logger: logging.Logger
    
    key_path = "/app/certs/cloud_ed25519_pub.pem"

    ota_poll_interval = 300

    _ota_thread: threading.Thread | None
    _ota_stop_event: threading.Event

    def setup(self) -> None:
        super().setup()  # type: ignore[misc]

        # create a thread 
        self._ota_stop_event = threading.Event()
        self._ota_thread = None

        self.state.setdefault("firmware_version", "1.0")
        
        # no token means auth is not enabled
        self._cloud_headers = {"Authorization": f"Bearer {token}"} if (token := os.getenv("CLOUD_API_TOKEN", "")) else {}
        
        ca_path = "/app/certs/ca.crt"
        self._cloud_verify = ca_path if os.getenv("CLOUD_TLS", "true") == "true" and os.path.exists(ca_path) else False
        
        self._ota_thread = threading.Thread(target=self._ota_loop, daemon=True)
        self._ota_thread.start()
        self.logger.info("[OTA] polling started — interval=%ss verify_sig=%s verify_sha=%s allow_dg=%s", self.ota_poll_interval, os.getenv("OTA_VERIFY_SIGNATURE", "true") == "true", os.getenv("OTA_VERIFY_CHECKSUM", "true") == "true", os.getenv("OTA_ALLOW_DOWNGRADE", "false") == "true")

    def stop(self) -> None:
        super().stop()  # type: ignore[misc]
        self._ota_stop_event.set()


    def _ota_loop(self) -> None:
        """polls the cloud at ota_poll_interval seconds"""
        interval = float(self.ota_poll_interval)

        while not self._ota_stop_event.is_set():
            try:
                self._ota_poll() # function so it does not skip the wait, too many returns for a flag
            except Exception as e:
                self.logger.error("[OTA] unhandled error in poll loop: %s", e)

            self._ota_stop_event.wait(interval)


    def _ota_poll(self) -> None:
        manifest = self._fetch_manifest()
        if manifest is None:
            return  

        available = manifest.get("version", "")
        current   = self.state.get("firmware_version", "1.0")
        
        # check version
        if not self._version_is_newer(available, current):
            self.logger.info("[OTA] up to date (current=%s available=%s)", current, available)
            return  
            
        # verify signature 
        if os.getenv("OTA_VERIFY_SIGNATURE", "true") == "true":
            if not self._verify_signature(manifest):
                self.logger.warning( f"[OTA] signature verification FAILED for version={available}, rejecting")
                return         
            self.logger.info("[OTA] signature OK")
        else:
            self.logger.warning("[OTA] signature verification SKIPPED (ota_verify_signature=false)")

        # get artifact
        artifact_bytes = self._fetch_artifact(manifest.get("artifact_url", ""))
        if artifact_bytes is None:
            return  
              
        # verify checksum
        if os.getenv("OTA_VERIFY_CHECKSUM", "true") == "true":
            if not hmac.compare_digest(hashlib.sha256(artifact_bytes).hexdigest(), manifest.get("sha256", "")):
                self.logger.warning(f"[OTA] checksum mismatch for version={available}, rejecting")
                return  
            self.logger.info("[OTA] checksum OK")
        else:
            self.logger.warning("[OTA] checksum verification SKIPPED (ota_verify_checksum=false)")

        # apply update
        self._apply_update(current, available, artifact_bytes)


    def _fetch_manifest(self) -> dict[str, Any] | None:
        """get the manifest json"""
        port   = 9443 if os.getenv("CLOUD_TLS", "true") == "true" else 9000
        scheme = "https" if (port == 9443) else "http"
        url = f"{scheme}://172.20.0.3:{port}/firmware/{os.getenv('DEVICE_TYPE')}/manifest"
        try:
            resp = requests.get(url, headers=self._cloud_headers, timeout=10, verify=self._cloud_verify)
            resp.raise_for_status()
            manifest = resp.json()
            self.logger.info("[OTA] manifest received: %s", manifest)
            return manifest
        except Exception as e:
            self.logger.error("[OTA] manifest fetch failed: %s", e)
            return None

    def _fetch_artifact(self, artifact_url: str) -> bytes | None:
        """get the artifact (update script)"""
        if not artifact_url:
            self.logger.error("[OTA] manifest has no artifact_url")
            return None

        try:
            resp = requests.get(artifact_url, headers=self._cloud_headers, timeout=30, verify=self._cloud_verify)
            resp.raise_for_status()
            self.logger.info("[OTA] artifact fetched (%d bytes)", len(resp.content))
            return resp.content
        except Exception as e:
            self.logger.error("[OTA] artifact fetch failed: %s", e)
            return None

    def _verify_signature(self, manifest: dict[str, Any]) -> bool:
        manifest_to_verify = {
            "version":         manifest["version"],
            "sha256":          manifest["sha256"],
            "artifact_url":    manifest["artifact_url"]
        }
        canonical = json.dumps(manifest_to_verify, sort_keys=True, separators=(",", ":")).encode()

        try:
            with open(self.key_path, "rb") as f:
                pub_key = load_pem_public_key(f.read())
            if not isinstance(pub_key, Ed25519PublicKey):
                self.logger.error("[OTA] key file is not an Ed25519 public key")
                return False
            pub_key.verify(base64.b64decode(manifest["signature"]), canonical)
            return True
        except InvalidSignature:
            return False
        except Exception as e:
            self.logger.error("[OTA] signature check error: %s", e)
            return False

    def _version_is_newer(self, available: str, current: str) -> bool:
        """compare if new update has higher version, for downgrad flag just compare if the version is the same"""
        if os.getenv("OTA_ALLOW_DOWNGRADE", "false") == "true":
            return available != current

        try:
            return tuple(int(x) for x in available.split(".")) > tuple(int(x) for x in current.split("."))
        except ValueError:
            return available > current

    def _apply_update(self, old_version: str, new_version: str, artifact: bytes) -> None:
        """run the artifact that was downloaded from the cloud and run it"""
        with tempfile.NamedTemporaryFile(suffix=".py", delete=False, mode="wb") as f:
            f.write(artifact)
            tmp_path = f.name

        try:
            os.chmod(tmp_path, 0o700)
            result = subprocess.run(["python3", tmp_path], capture_output=True, text=True)
            if result.returncode != 0:
                self.logger.error("[OTA] script exited %d: %s", result.returncode, result.stderr.strip())
            else:
                self.logger.info("[OTA] %s", result.stdout.strip())
        finally:
            os.unlink(tmp_path)

        self.state["firmware_version"] = new_version
        self.logger.info("[OTA] update applied: %s > %s", old_version, new_version)



class TelemetryCapable:
    """send device data periodically in its own thread bc we need a different interval"""

    device_id: str
    state: dict
    logger: logging.Logger
    
    _telemetry_stop_event: threading.Event
    _telemetry_thread:     threading.Thread | None
    interval: int = 60

    def setup(self) -> None:
        super().setup()  # type: ignore[misc]
        
        self._telemetry_stop_event = threading.Event()
        self._telemetry_thread     = None
        
        self._telemetry_thread = threading.Thread(target=self._telemetry_loop, daemon=True)
        self._telemetry_thread.start()
        
    def stop(self) -> None:
        super().stop()  # type: ignore[misc]
        self._telemetry_stop_event.set()
            
    def _telemetry_loop(self) -> None:
        while not self._telemetry_stop_event.is_set():
            payload = {
                "device_id":        self.device_id,
                "timestamp":        datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "firmware_version": self.state.get("firmware_version", "1.0"),
                "uptime_seconds":   int(time.monotonic()),
                "data":             self.state.get("last_published", {}),
            }

            port = 9443 if os.getenv("CLOUD_TLS", "true") == "true" else 9000
            url  = f"{'https' if port == 9443 else 'http'}://172.20.0.3:{port}/telemetry"
            cloud_headers = {"Authorization": f"Bearer {token}"} if (token := os.getenv("CLOUD_API_TOKEN", "")) else {}
            ca_path = "/app/certs/ca.crt"
            cloud_verify = ca_path if (port == 9443) and os.path.exists(ca_path) else False

            try:
                resp = requests.post(url, json=payload, headers=cloud_headers, timeout=5, verify=cloud_verify)
                resp.raise_for_status()
            except Exception as e:
                self.logger.warning("[Telemetry] POST failed: %s", e)

            self._telemetry_stop_event.wait(self.interval)



