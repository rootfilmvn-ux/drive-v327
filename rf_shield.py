import os, sys, json, base64

_XOR_KEY = b'RF_STUDIO_2026_SHIELD_@9981'
_ENC_SECRET = 'KWQ2PSchJSUjOlYSCE19MCQgICIwACldGwITZnVoa21mcnx4awcHH0IxIXB6Ki4pbXIAD1xaIyhqZmxjdn4qLFYHBlc5NXA8ay00LzMXXldeNSo6JicwNiogMUZVXEJxMCckZ2BmLzJWU11SJhk2N3ZvZjsgMEZWW1oyNzogMyk3KzVdUFcTfmQ+JiA9Gzw9NhAKEF4rJzg6f2NrPiNaVk1fJjVxNDs6IyUqcVFfXxkwfCcoMDgsbW9YTExZcGp9Jzs+IScQKkBZEAx9Ozw9NT9+cG9WWE1FOnRxNDs6IyUqPkJZQRg8PCVmMSMvOi4bFRpQJzI3DCQnKz8mO1dCbU5qY3EWJik2Kx9MS1QTaGQ3JyAlN3NgcEVHRRg4PCcuKSklLylKF1teP2kwMiEhLHtgKQMfUVMtJztraW4nMylcV0xuISM8ITEhZnNtGH1zYWYHfiAmcwQ0CixJcUF2Jgdqa2EEAygGMHUFVXIcCyxraW42OiRQS11SJhkqIT0mZnMUfVpERkZlfGclKi8lMyhWSkwTDzsi'

def check_anti_debug():
    if sys.gettrace() is not None:
        os._exit(1)

def get_embedded_client_secret_dict():
    check_anti_debug()
    if not _ENC_SECRET:
        return {}
    raw = base64.b64decode(_ENC_SECRET.encode("ascii"))
    plain = bytes([b ^ _XOR_KEY[i % len(_XOR_KEY)] for i, b in enumerate(raw)])
    return json.loads(plain.decode("utf-8"))
