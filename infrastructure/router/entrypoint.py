# project/infrastructure/router/entrypoint.py

import os
import subprocess
import time

IOT_NET = "192.168.10.0/24"
CLOUD_NET = "172.20.0.0/24"
CLOUD_IP  = "172.20.0.3"


def run(cmd: list[str]) -> None:
    subprocess.run(cmd, check=True)


def main() -> None:
    restrict_iot_to_cloud = os.getenv("RESTRICT_IOT_TO_CLOUD", "true") == "true"

    # enable ip4 forwarding
    run(["sysctl", "-w", "net.ipv4.ip_forward=1"])

    # flush old rules
    run(["iptables", "-F"])
    run(["iptables", "-t", "nat", "-F"])

    # default deny all forwarding
    run(["iptables", "-P", "FORWARD", "DROP"])

    # allow return traffic
    run(["iptables", "-A", "FORWARD", "-m", "conntrack", "--ctstate", "ESTABLISHED,RELATED", "-j", "ACCEPT"])

    # nat outbound iot traffic
    run(["iptables", "-t", "nat", "-A", "POSTROUTING", "-s", IOT_NET, "-j", "MASQUERADE"])

    # accept rules
    if restrict_iot_to_cloud:
        run(["iptables", "-A", "FORWARD", "-s", IOT_NET, "-d", CLOUD_IP, "-j", "ACCEPT"])
        print(f"[router] IOT -> cloud ({CLOUD_IP})", flush=True)
    else:
        run(["iptables", "-A", "FORWARD", "-s", IOT_NET, "-d", CLOUD_NET, "-j", "ACCEPT"])
        print(f"[router] IOT -> internet subnet ({CLOUD_NET})", flush=True)

    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main()