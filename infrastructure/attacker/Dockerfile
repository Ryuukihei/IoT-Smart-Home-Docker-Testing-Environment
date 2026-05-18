FROM debian:bookworm-20260421-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
      nmap \
      curl \
      wget \
      netcat-traditional \
      ncat \
      telnet \
      iputils-ping \
      net-tools \
      iproute2 \
      dnsutils \
      arp-scan \
      arping \
      tcpdump \
      hping3 \
      ettercap-text-only \
      iptables \
      mosquitto-clients \
      openssl \
      vim \
      nano \
      less \
      gawk \
      jq \
      python3 \
      python3-pip && \
    rm -rf /var/lib/apt/lists/*

# bc of "This environment is externally managed"
RUN pip install --no-cache-dir --break-system-packages \
      paho-mqtt \
      requests \
      aiocoap \
      mitmproxy

COPY infrastructure/attacker/wordlists /wordlists

CMD ["/bin/sh", "-c", "echo 'Container ready. Attach with docker exec.' && tail -f /dev/null"]