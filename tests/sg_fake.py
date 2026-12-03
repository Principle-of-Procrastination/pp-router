"""A stand-in for sg-gateway: an OpenAI-compatible server that requires client
certificates, with switchable per-model failures and a /health report."""

import json
import socket
import ssl
import subprocess
import threading
import time
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

USAGE = {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15}


def make_certificates(folder: Path) -> dict[str, Path]:
    """CA, server (127.0.0.1) and client certificates with the extensions strict X.509
    verification expects."""

    def run(*args):
        subprocess.run(["openssl", *args], cwd=folder, check=True, capture_output=True)

    run("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca.key", "-out", "ca.crt",
        "-days", "2", "-subj", "/CN=pp-test-ca",
        "-addext", "basicConstraints=critical,CA:TRUE",
        "-addext", "keyUsage=critical,keyCertSign,cRLSign",
        "-addext", "subjectKeyIdentifier=hash")
    for name, cn, usage, san in (
        ("server", "127.0.0.1", "serverAuth", "IP:127.0.0.1,DNS:localhost"),
        ("client", "pp-router-gz", "clientAuth", "DNS:pp-router-gz"),
    ):
        (folder / f"{name}.ext").write_text(
            "basicConstraints=critical,CA:FALSE\n"
            "keyUsage=critical,digitalSignature,keyEncipherment\n"
            f"extendedKeyUsage={usage}\n"
            f"subjectAltName={san}\n"
            "subjectKeyIdentifier=hash\n"
            "authorityKeyIdentifier=keyid,issuer\n"
        )
        run("req", "-newkey", "rsa:2048", "-nodes", "-keyout", f"{name}.key", "-out",
            f"{name}.csr", "-subj", f"/CN={cn}")
        run("x509", "-req", "-in", f"{name}.csr", "-CA", "ca.crt", "-CAkey", "ca.key",
            "-CAcreateserial", "-out", f"{name}.crt", "-days", "2", "-extfile", f"{name}.ext")
    return {n: folder / n for n in ("ca.crt", "server.crt", "server.key", "client.crt", "client.key")}


class FakeSgGateway:
    def __init__(self, certs: dict[str, Path]):
        self.certs = certs
        self.state = {"fail": {}, "pools": {}, "health_status": 200, "calls": []}
        self.app = self._app()
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.base = f"https://127.0.0.1:{self.port}/v1"
        self.server = None
        self.thread = None

    def _app(self):
        app = FastAPI()
        state = self.state

        @app.get("/health")
        async def health():
            return JSONResponse({"pools": state["pools"]}, status_code=state["health_status"])

        @app.post("/v1/chat/completions")
        async def completions(request: Request):
            body = await request.json()
            model = body["model"]
            state["calls"].append({"model": model, "messages": body["messages"]})
            status = state["fail"].get(model)
            if status:
                return JSONResponse({"error": {"message": "pool busy"}}, status_code=status)
            if not body.get("stream"):
                return {
                    "id": "vllm-1", "object": "chat.completion", "created": 1, "model": model,
                    "system_fingerprint": "vllm-0.9-" + model,
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "好的"},
                                 "finish_reason": "stop"}],
                    "usage": USAGE,
                }

            async def events():
                base = {"id": "vllm-2", "object": "chat.completion.chunk", "created": 1,
                        "model": model, "system_fingerprint": "vllm-0.9-" + model}
                for piece in ("好", "的"):
                    chunk = {**base, "choices": [{"index": 0, "delta": {"content": piece},
                                                  "finish_reason": None}]}
                    yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
                end = {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
                yield f"data: {json.dumps(end)}\n\n"
                yield f"data: {json.dumps({**base, 'choices': [], 'usage': USAGE})}\n\n"
                yield "data: [DONE]\n\n"

            return StreamingResponse(events(), media_type="text/event-stream")

        return app

    def start(self):
        config = uvicorn.Config(
            self.app, host="127.0.0.1", port=self.port, log_level="warning",
            ssl_certfile=str(self.certs["server.crt"]), ssl_keyfile=str(self.certs["server.key"]),
            ssl_ca_certs=str(self.certs["ca.crt"]), ssl_cert_reqs=ssl.CERT_REQUIRED,
        )
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        deadline = time.time() + 10
        while not self.server.started:
            if time.time() > deadline:
                raise RuntimeError("fake sg-gateway did not start")
            time.sleep(0.05)

    def stop(self):
        if self.server:
            self.server.should_exit = True
            self.thread.join(timeout=5)
