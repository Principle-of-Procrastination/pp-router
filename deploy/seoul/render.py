"""Render the two Router hosts' public configuration locally. No credentials required."""

import argparse
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path

HERE = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shanghai-ip", required=True, type=IPv4Address)
    parser.add_argument("--seoul-ip", required=True, type=IPv4Address)
    parser.add_argument("--bridge", required=True, type=IPv4Network)
    parser.add_argument("--bridge-gateway", required=True, type=IPv4Address)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    if args.shanghai_ip == args.seoul_ip:
        parser.error("Shanghai and Seoul require different addresses")
    if not args.bridge.is_private or args.bridge_gateway not in args.bridge:
        parser.error("Expected a private Docker subnet and its gateway")

    values = {
        "@SHANGHAI_IP@": args.shanghai_ip,
        "@SEOUL_IP@": args.seoul_ip,
        "@BRIDGE_CIDR@": args.bridge,
        "@BRIDGE_GATEWAY@": args.bridge_gateway,
    }

    def render(name):
        text = (HERE / (name + ".template")).read_text()
        for field, value in values.items():
            text = text.replace(field, str(value))
        return text

    # Keep standalone clients and platform login on the original Shanghai server.
    base = (HERE.parent / "nginx-https.conf.template").read_text()
    anchor = "    location /v1/ {"
    if base.count(anchor) != 1:
        parser.error("Check the Shanghai v1 location before adding Suite routing")
    base = base.replace("${PUBLIC_HOST}", str(args.shanghai_ip))
    location = (HERE / "shanghai-location.conf").read_text()
    shanghai = render("shanghai-map.conf") + "\n" + base.replace(anchor, location + anchor)

    args.out.mkdir(parents=True, exist_ok=False)
    (args.out / "shanghai-nginx.conf").write_text(shanghai)
    for name in ("pp-router-http.conf", "pp-router-ip.conf", "pp-router-suite.conf", "renew"):
        (args.out / name).write_text(render(name))
    (args.out / "renew").chmod(0o700)


if __name__ == "__main__":
    main()
