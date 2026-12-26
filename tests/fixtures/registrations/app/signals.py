from django.dispatch import Signal

order_paid = Signal()
order_closed = Signal()
CALLBACKS: list = []


class Hooks:
    def __init__(self):
        self.callbacks = []

    def add_callback(self, callback):
        self.callbacks.append(callback)
        self.callbacks.insert(0, callback)

    def install(self):
        self.callbacks.append(self.report)

    def run(self):
        for callback in self.callbacks:
            callback()
        for callback in self.callbacks:
            print(callback)

    def report(self):
        order_closed.send(sender=self)


def register(callback):
    CALLBACKS.append(callback)


async def run_all():
    for callback in CALLBACKS:
        await callback()


CALLBACKS.append(run_all)
order_paid.send_robust(None)
