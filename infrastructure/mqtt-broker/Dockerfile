ARG MOSQUITTO_VERSION=2.0.18
FROM eclipse-mosquitto:${MOSQUITTO_VERSION}

COPY certs/ca.crt /app/certs/ca.crt
COPY certs/broker.crt /app/certs/broker.crt
COPY certs/broker.key /app/certs/broker.key

COPY infrastructure/mqtt-broker/entrypoint.sh /entrypoint.sh

RUN chmod +x /entrypoint.sh

ENTRYPOINT ["/entrypoint.sh"]