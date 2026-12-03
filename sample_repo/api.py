from shop import checkout


def handle_request(payload):
    return checkout(payload["cart"])
