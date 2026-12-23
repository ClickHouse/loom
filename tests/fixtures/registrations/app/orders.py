import app.bus as events
from app.bus import bus
from django.db.models.signals import post_save as saved
from django.dispatch import receiver

from . import signals
from .mail import LIMIT, Mailer, send_receipt
from .signals import CALLBACKS, order_paid

bus.on("paid", send_receipt)
CALLBACKS.append(send_receipt)


@bus.on("paid")
async def count(order):
    bus.emit("counted", order)


@receiver(order_paid)
def on_paid(sender, **kwargs):
    signals.order_closed.send(sender=sender)


@receiver([saved, signals.order_closed], sender=Mailer)
def on_any(sender, **kwargs): ...


class Orders:
    def __init__(self, hooks: signals.Hooks, mailer: Mailer):
        self.mailer = mailer
        self.mailer.on("sent", self.sent)
        hooks.add_callback(self.sent)
        order_paid.connect(self.sent, sender=Orders)
        self.clicked.connect(Orders.sent)
        events.bus.once("paid", self.sent)

    def sent(self):
        def later():
            return LIMIT

        bus.once("later", later)


def nothing(socket, bus, name, handler):
    socket.connect(name)
    socket.send(name)
    socket.connect(on_paid)
    bus.emit("paid")
    events.bus.on(f"paid-{name}", on_paid)
    events.bus.on("paid" "late", on_paid)
    events.bus.on("paid", lambda: on_paid(name))
    events.bus.on("paid", handler)
    events.bus.add_callback(Mailer)
    events.bus.add_callback(LIMIT)
    events.bus.receiver(order_paid)(on_paid)


order_paid.connect(sender=Orders, receiver=on_paid)
