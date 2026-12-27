"""Accounts that several threads use at the same time."""

import threading
import time


class Account:
    def __init__(self, name, cents=0):
        self.name, self.cents, self.lock = name, cents, threading.Lock()


def transfer(source, target, cents):
    with source.lock:
        if source.cents < cents:
            return False
        time.sleep(0)
        with target.lock:
            source.cents -= cents
            target.cents += cents
    return True


def pay_out(account, cents):
    if account.cents < cents:
        return False
    time.sleep(0)
    account.cents -= cents
    return True
