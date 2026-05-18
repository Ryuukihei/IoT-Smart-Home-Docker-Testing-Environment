#!/bin/sh
# project/infrastructure/mqtt-broker/entrypoint.sh

# exit if any command fails or uninitialized variable is accessed
set -eu

MQTT_AUTH="${MQTT_AUTH:-true}"
MQTT_ACL="${MQTT_ACL:-true}"

mkdir -p /mosquitto/config /mosquitto/data

# heredoc overwrite
# create mosquitto.conf
cat > /mosquitto/config/mosquitto.conf <<EOF

log_dest stdout
log_type error
log_type warning
log_type notice
log_type information

per_listener_settings true

listener 1883
EOF


# create password_file
if [ "$MQTT_AUTH" = "true" ]; then
    # if not mqtt username/password exit
: "${MQTT_USERNAME:?MQTT_USERNAME is required when MQTT_AUTH=true}"
: "${MQTT_PASSWORD:?MQTT_PASSWORD is required when MQTT_AUTH=true}"

# create file when writing first user/pass pair then append
# shared user/pass for all devices
mosquitto_passwd -b -c /mosquitto/config/password_file "$MQTT_USERNAME" "$MQTT_PASSWORD"

# hub user/pass
if [ -n "${HUB_USERNAME:-}" ] && [ -n "${HUB_PASSWORD:-}" ]; then
    mosquitto_passwd -b /mosquitto/config/password_file "$HUB_USERNAME" "$HUB_PASSWORD"
fi

# admin user/pass
if [ -n "${ADMIN_USERNAME:-}" ] && [ -n "${ADMIN_PASSWORD:-}" ]; then
    mosquitto_passwd -b /mosquitto/config/password_file "$ADMIN_USERNAME" "$ADMIN_PASSWORD"
fi

chmod 0640 /mosquitto/config/password_file
fi


# create acl.conf
if [ "$MQTT_ACL" = "true" ]; then
    cat > /mosquitto/config/acl.conf <<EOF
pattern write home/+/%c/state
pattern read home/+/%c/cmd

user hub
topic readwrite home/#

user admin
topic readwrite #
EOF

# Warning: File /mosquitto/config/acl.conf has world readable permissions. Future versions will refuse to load this file.  To fix this, use `chmod 0700 /mosquitto/config/acl.conf`
chmod 0700 /mosquitto/config/acl.conf
fi




# add auth and acl per port
if [ "$MQTT_AUTH" = "true" ]; then
    cat >> /mosquitto/config/mosquitto.conf <<EOF
allow_anonymous false
password_file /mosquitto/config/password_file
EOF
else
    cat >> /mosquitto/config/mosquitto.conf <<EOF
allow_anonymous true
EOF
fi

if [ "$MQTT_ACL" = "true" ]; then
    cat >> /mosquitto/config/mosquitto.conf <<EOF
acl_file /mosquitto/config/acl.conf
EOF
fi




cat >> /mosquitto/config/mosquitto.conf <<EOF
listener 8883
cafile /app/certs/ca.crt
certfile /app/certs/broker.crt
keyfile /app/certs/broker.key
require_certificate true
EOF


if [ "$MQTT_AUTH" = "true" ]; then
    cat >> /mosquitto/config/mosquitto.conf <<EOF
allow_anonymous false
password_file /mosquitto/config/password_file
EOF
else
    cat >> /mosquitto/config/mosquitto.conf <<EOF
allow_anonymous true
EOF
fi

if [ "$MQTT_ACL" = "true" ]; then
    cat >> /mosquitto/config/mosquitto.conf <<EOF
acl_file /mosquitto/config/acl.conf
EOF
fi



# created as root, ownership to mosquitto user before exec passes to mosquitto
chown -R mosquitto:mosquitto /mosquitto/config /mosquitto/data

exec mosquitto -c /mosquitto/config/mosquitto.conf