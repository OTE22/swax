"""Accounts that several threads use at the same time."""

import itertools
import threading

_numbers = itertools.count()


class Account:
    def __init__(self, name, cents=0):
        self.name, self.cents, self.lock = name, cents, threading.Lock()
        self.number = next(_numbers)


def transfer(source, target, cents):
    if source is target:
        with source.lock:
            return source.cents >= cents
    first, second = sorted((source, target), key=lambda a: a.number)    # all take the locks in the same order
    with first.lock, second.lock:
        if source.cents < cents:
            return False
        source.cents -= cents
        target.cents += cents
    return True


def pay_out(account, cents):
    with account.lock:
        if account.cents < cents:
            return False
        account.cents -= cents
    return True
