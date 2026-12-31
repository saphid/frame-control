"""A small BlueZ on a private bus, with an iPhone that pairs and shares notifications (ANCS).

test_iphone.py runs it so the real vendored Bluetooth helper has something to talk to. It
covers what the helper uses: the object manager, one adapter, the pairing agent, LE
advertising, and ANCS's three GATT characteristics. It is not a model of a real iPhone.

Usage: DBUS_SYSTEM_BUS_ADDRESS=... python3 bluez_sim.py    (prints "ready"; stdin: one
notification per line as {"uid", "app_id", "app", "title", "message", "flags"})
"""
import json
import os
import struct
import sys

import dbus
import dbus.service
from dbus.mainloop.glib import DBusGMainLoop
from gi.repository import GLib

PROPS, OBJECTS = "org.freedesktop.DBus.Properties", "org.freedesktop.DBus.ObjectManager"
ADAPTER, DEVICE = "org.bluez.Adapter1", "org.bluez.Device1"
ADVERTISING, AGENTS = "org.bluez.LEAdvertisingManager1", "org.bluez.AgentManager1"
SERVICE, CHARACTERISTIC = "org.bluez.GattService1", "org.bluez.GattCharacteristic1"
HCI, PHONE = "/org/bluez/hci0", "/org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF"
ANCS = PHONE + "/service0010"
SOURCE, CONTROL, DATA = (f"{ANCS}/char00{n}" for n in (11, 14, 16))
CODE = 48213  # shown as 048213

DBusGMainLoop(set_as_default=True)
bus = dbus.SystemBus()
objects, sent = {}, {}


def emit(path, interface, **changed):
    objects[path][interface].update(changed)
    nodes[path].PropertiesChanged(interface, dbus.Dictionary(changed, signature="sv"), dbus.Array([], signature="s"))


class Node(dbus.service.Object):
    def __init__(self, path, interfaces):
        super().__init__(bus, path)
        self.path = path
        if interfaces:
            objects[path] = interfaces

    @dbus.service.method(PROPS, in_signature="ss", out_signature="v")
    def Get(self, interface, name):
        return objects[self.path][interface][name]

    @dbus.service.method(PROPS, in_signature="s", out_signature="a{sv}")
    def GetAll(self, interface):
        return objects[self.path][interface]

    @dbus.service.method(PROPS, in_signature="ssv")
    def Set(self, interface, name, value):
        emit(self.path, interface, **{str(name): value})
        print(json.dumps({"set": str(name), "to": int(value)}), flush=True)

    @dbus.service.signal(PROPS, signature="sa{sv}as")
    def PropertiesChanged(self, interface, changed, invalidated):
        pass


class Root(Node):
    @dbus.service.method(OBJECTS, out_signature="a{oa{sa{sv}}}")
    def GetManagedObjects(self):
        return dbus.Dictionary({dbus.ObjectPath(p): i for p, i in objects.items()}, signature="oa{sa{sv}}")

    @dbus.service.signal(OBJECTS, signature="oa{sa{sv}}")
    def InterfacesAdded(self, path, interfaces):
        pass


class Agents(Node):
    agent = None

    @dbus.service.method(AGENTS, in_signature="os", sender_keyword="sender")
    def RegisterAgent(self, path, capability, sender=None):
        Agents.agent = (sender, path)

    @dbus.service.method(AGENTS, in_signature="o")
    def RequestDefaultAgent(self, path):
        pass

    @dbus.service.method(AGENTS, in_signature="o")
    def UnregisterAgent(self, path):
        Agents.agent = None


class Adapter(Node):
    @dbus.service.method(ADVERTISING, in_signature="oa{sv}")
    def RegisterAdvertisement(self, path, options):
        if Agents.agent:  # a pairing window: the iPhone's owner taps "Frame"
            GLib.timeout_add(100, self.tap)

    @dbus.service.method(ADVERTISING, in_signature="o")
    def UnregisterAdvertisement(self, path):
        pass

    @dbus.service.method(ADAPTER, in_signature="o")
    def RemoveDevice(self, path):
        for p in [p for p in objects if p.startswith(str(path))]:
            del objects[p]
        print(json.dumps({"removed": str(path)}), flush=True)

    def tap(self):
        add(PHONE, {DEVICE: {"Address": "AA:BB:CC:DD:EE:FF", "Alias": "Sam's iPhone", "Adapter": dbus.ObjectPath(HCI),
                             "Paired": False, "Connected": True, "ServicesResolved": False, "Icon": "phone"}})
        agent = dbus.Interface(bus.get_object(*Agents.agent), "org.bluez.Agent1")
        agent.RequestConfirmation(dbus.ObjectPath(PHONE), dbus.UInt32(CODE), reply_handler=self.paired,
                                  error_handler=lambda e: print(json.dumps({"rejected": True}), flush=True), timeout=60)
        return False

    def paired(self):
        emit(PHONE, DEVICE, Paired=dbus.Boolean(True))
        add(ANCS, {SERVICE: {"UUID": "7905f431-b5ce-4e99-a40f-4b1e122d00d0", "Device": dbus.ObjectPath(PHONE)}})
        for path, uuid in ((SOURCE, "9fbf120d-6301-42d9-8c58-25e699a21dbd"), (CONTROL, "69d1d8f3-45e1-49a8-9821-9bbdfdaad9d9"),
                           (DATA, "22eac6e9-24d6-4bb5-be44-b36ace7c7bfb")):
            add(path, {CHARACTERISTIC: {"UUID": uuid, "Service": dbus.ObjectPath(ANCS)}}, Characteristic)
        emit(PHONE, DEVICE, ServicesResolved=dbus.Boolean(True))


class Characteristic(Node):
    @dbus.service.method(CHARACTERISTIC)
    def StartNotify(self):
        if self.path == SOURCE:
            print(json.dumps({"listening": True}), flush=True)

    @dbus.service.method(CHARACTERISTIC)
    def StopNotify(self):
        pass

    @dbus.service.method(CHARACTERISTIC, in_signature="aya{sv}")
    def WriteValue(self, value, options):
        value = bytes(value)
        if value[0] == 0:  # Get Notification Attributes
            n = sent[struct.unpack("<I", value[1:5])[0]]
            reply = value[:5]
            for number, text in ((0, n["app_id"]), (1, n["title"]), (2, ""), (3, n["message"]), (5, "20261231T100000")):
                text = text.encode()
                reply += struct.pack("<BH", number, len(text)) + text
        else:  # Get App Attributes
            app_id = value[1:value.index(b"\0", 1)].decode()
            name = next(n["app"] for n in sent.values() if n["app_id"] == app_id).encode()
            reply = b"\1" + app_id.encode() + b"\0" + struct.pack("<BH", 0, len(name)) + name
        for at in range(0, len(reply), 20):  # an iPhone splits it to fit the link
            GLib.idle_add(send, DATA, reply[at:at + 20])


def send(path, data):
    emit(path, CHARACTERISTIC, Value=dbus.Array(data, signature="y"))
    return False


nodes = {}


def add(path, interfaces, kind=Node):
    if path in nodes:
        objects[path] = interfaces
    else:
        nodes[path] = kind(path, interfaces)
    nodes["/"].InterfacesAdded(path, interfaces)


pending = b""


def notify(fd, condition):
    global pending
    chunk = os.read(fd, 65536)
    if not chunk:
        loop.quit()
        return False
    *lines, pending = (pending + chunk).split(b"\n")
    for line in lines:
        n = json.loads(line)
        sent[n["uid"]] = n
        send(SOURCE, struct.pack("<BBBBI", 0, n.get("flags", 0), 0, 1, n["uid"]))
    return True


nodes["/"] = Root("/", None)
nodes["/org/bluez"] = Agents("/org/bluez", None)
nodes[HCI] = Adapter(HCI, {ADAPTER: {"Powered": True, "Pairable": False, "PairableTimeout": dbus.UInt32(0)}, ADVERTISING: {}})
objects[HCI][ADVERTISING] = dbus.Dictionary({}, signature="sv")
name = dbus.service.BusName("org.bluez", bus)
loop = GLib.MainLoop()
GLib.io_add_watch(sys.stdin.fileno(), GLib.PRIORITY_DEFAULT, GLib.IO_IN | GLib.IO_HUP, notify)
print("ready", flush=True)
loop.run()
