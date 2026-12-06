"""Tiny route registry. Stands in for a web framework so the sample has real route decorators."""

ROUTES = {}


def _route(method, path):
    def register(fn):
        ROUTES[f"{method} {path}"] = fn
        return fn
    return register


def get(path):
    return _route("GET", path)


def post(path):
    return _route("POST", path)
