import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app

app.CONFIG = {
    "server_ip": "127.0.0.1",
    "vpn_port": 443,
    "private_key": os.environ["NEXO_TEST_PRIVATE_KEY"],
    "public_key": os.environ["NEXO_TEST_PUBLIC_KEY"],
    "short_id": os.environ["NEXO_TEST_SHORT_ID"],
    "reality_dest": "127.0.0.1:9443",
    "client_server_name": "1.1.1.1",
}
app.xray_clients = lambda: [{
    "id": "00000000-0000-4000-8000-000000000001",
    "email": "nexo-user-1",
    "flow": "xtls-rprx-vision",
}]
print(json.dumps(app.build_xray_config()))
