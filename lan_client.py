"""Klient HTTPS. Klucz konta jest przechowywany tylko w pamięci procesu."""
from datetime import datetime
import http.client
import json
import ssl
from metalbox_core import SCHEMA_VERSION, MetalboxStore

PORT = 8743


class RemoteStore:
    _normalize_plan_order_code = staticmethod(MetalboxStore._normalize_plan_order_code)
    _normalize_plan_deadline = staticmethod(MetalboxStore._normalize_plan_deadline)

    def __init__(self, host, token, certificate, port=PORT):
        self.host = host.strip()
        self.token = token.strip()
        self.port = port
        if not self.token or not self.host or any(c in self.host for c in "/@?#"):
            raise ValueError("Sprawdź adres i klucz konta.")
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.context.load_verify_locations(cafile=str(certificate))
        self.identity = self.call("identity")
        if self.identity["schema"] != SCHEMA_VERSION:
            raise ValueError("Niezgodne wersje serwera i klienta.")

    def call(self, operation, *args, **kwargs):
        if operation == "production_report":
            args = [a.astimezone().isoformat() if isinstance(a,datetime) else a for a in args]
        data = json.dumps([operation, args, kwargs], allow_nan=False).encode()
        conn = http.client.HTTPSConnection(self.host, self.port, context=self.context, timeout=15)
        try:
            conn.request("POST", "/pilot", data, {"Authorization":"Bearer "+self.token,
                         "Content-Type":"application/json"})
            response = conn.getresponse()
            result = json.loads(response.read())
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise ValueError("Brak potwierdzenia serwera. Sprawdź połączenie, certyfikat i historię przed ponowieniem.") from exc
        finally:
            conn.close()
        if response.status != 200:
            raise ValueError(result.get("error","Błąd połączenia."))
        return result["value"]

    def __getattr__(self, name):
        if name.startswith("_") or not hasattr(MetalboxStore,name):
            raise AttributeError(name)
        return lambda *args, **kwargs: self.call(name, *args, **kwargs)
