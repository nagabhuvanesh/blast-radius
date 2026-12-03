from billing import charge


def checkout(cart):
    return charge(sum(cart))
