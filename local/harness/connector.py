"""Shared duel connector: tracks client-visible 3.3.5a state and calls the agent's start and tick."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import json
import os
import struct
import sys
import threading
import time
import traceback
import zlib

import grpc
from google.protobuf.empty_pb2 import Empty
from google.protobuf.struct_pb2 import Struct
from grpc_health.v1 import health, health_pb2_grpc
from api.module.v1.session_pb2 import SendPacketRequest
from api.module.v1.session_pb2_grpc import SessionStub
import connector_pb2_grpc

TICK = 0.1  # Seconds between ticks, and the time one tick may take.
MOVES = {*range(0xb5, 0xc2), 0xda, 0xee}  # MSG_MOVE_* packets: a packed mover GUID, then movement info.


class Reader:
    """A cursor over one packet's bytes."""

    def __init__(self, data):
        self.data, self.pos = data, 0

    def read(self, fmt):
        """Unpack little-endian values; pad codes such as 4x skip bytes."""
        values = struct.unpack_from('<' + fmt, self.data, self.pos)
        self.pos += struct.calcsize('<' + fmt)
        return values[0] if len(values) == 1 else values

    def guid(self):
        """Read a packed GUID: a mask byte, then only the GUID's non-zero bytes."""
        mask = self.read('B')
        return sum(self.read('B') << 8 * i for i in range(8) if mask >> i & 1)


def packed(guid):
    """Pack a GUID the same way, for packets this client sends."""
    octets = guid.to_bytes(8, 'little')
    return bytes([sum(1 << i for i, octet in enumerate(octets) if octet), *filter(None, octets)])


def movement(r):
    """Read movement info; return its flags and [x, y, z, orientation]."""
    flags, extra = r.read('IH4x')  # Movement flags, extra flags, then a timestamp.
    position = list(r.read('4f'))
    if flags & 0x200:  # On a transport.
        r.guid()
        r.read('25x' if extra & 0x400 else '21x')
    # Fall time, then optional pitch, jump and spline elevation.
    r.read('%dx' % (4 + 4 * bool(flags & 0x2200000 or extra & 0x20) + 16 * bool(flags & 0x1000) + 4 * bool(flags & 0x4000000)))
    return flags, position


def placement(r):
    """Skip the movement block of an object update; return the object's position if it has one."""
    flags, position = r.read('H'), None
    if flags & 0x20:  # Living: movement info, nine speeds, and any spline.
        moving, position = movement(r)
        r.read('36x')
        if moving & 0x8000000:  # A spline: facing and timing, then its points, mode and end point.
            spline = r.read('I')
            r.read('%dx' % (28 + (4 if spline & 0x20000 else 8 if spline & 0x10000 else 12 if spline & 0x8000 else 0)))
            r.read('%dx' % (r.read('I') * 12 + 13))
    elif flags & 0x100:  # Positioned relative to a transport.
        r.guid()
        position = list(r.read('3f12xf4x'))
    elif flags & 0x40:  # A stationary object.
        position = list(r.read('4f'))
    r.read('%dx' % (4 * bool(flags & 8) + 4 * bool(flags & 0x10)))  # Optional GUID halves.
    if flags & 4:  # The unit's target.
        r.guid()
    # Optional transport timer, vehicle and rotation.
    r.read('%dx' % (4 * bool(flags & 2) + 8 * bool(flags & 0x80) + 8 * bool(flags & 0x200)))
    return position


def fields(r):
    """Read changed update fields: mask words, then one value per set bit, keyed by field index."""
    masks = [r.read('I') for _ in range(r.read('B'))]
    return {32 * block + bit: r.read('I') for block, mask in enumerate(masks) for bit in range(32) if mask >> bit & 1}


def load(context):
    """Import the agent's harness and start it; runs on the callback thread."""
    sys.path.insert(0, '/harness')
    import harness
    return harness.tick, harness.start(context)


class Duel(connector_pb2_grpc.DuelServicer):
    """The module's API for one logged-in fighter: its state, its harness loop and its duel."""

    def __init__(self):
        # The client's own API on its socket; the connector sends packets through it.
        self.session = SessionStub(grpc.insecure_channel('unix:' + os.environ['AGENT_WOW_SESSION_SOCKET']))
        self.guid, self.name = int(os.environ['AGENT_WOW_CHARACTER_GUID']), os.environ['AGENT_WOW_CHARACTER_NAME']
        self.lock, self.stopped = threading.RLock(), threading.Event()  # Each Prepare makes a new stopped event.
        self.map_id = self.position = self.arbiter = self.starts_at = None
        self.players, self.spells, self.cooldowns = {}, set(), {}  # Players in sight, known spells, cooldown ends.
        # Packets since the last tick (the newest 256), a cast counter, ticks run, and the last error.
        self.events, self.casts, self.ticks, self.error = deque(maxlen=256), 0, 0, ''
        self.match = {'phase': 'waiting', 'opponent': None, 'winner': None}
        self.stopped.set()

    def track(self, opcode, data):
        """Update client-visible state from one server packet."""
        r, now = Reader(data), time.monotonic()
        if opcode == 0x236:  # SMSG_LOGIN_VERIFY_WORLD
            self.map_id, *self.position = r.read('I4f')
        elif opcode == 0x12a:  # SMSG_INITIAL_SPELLS: known spells, then cooldown records.
            self.spells = {r.read('I2x') for _ in range(r.read('xH'))}
            r.read('2x')
            while r.pos < len(data):
                spell, duration, category = r.read('I4x2I')
                self.cooldowns[spell] = now + max(duration, category) / 1000
        elif opcode == 0x134:  # SMSG_SPELL_COOLDOWN
            owner = r.read('Qx')
            while r.pos < len(data):
                spell, duration = r.read('2I')
                if owner == self.guid:
                    self.cooldowns[spell] = now + duration / 1000
        elif opcode in (0xa9, 0x1f6):  # SMSG_UPDATE_OBJECT, SMSG_COMPRESSED_UPDATE_OBJECT
            r = Reader(zlib.decompress(data[4:])) if opcode == 0x1f6 else r
            for _ in range(r.read('I')):
                kind = r.read('B')
                if kind > 5:
                    raise ValueError('Unknown object update type')
                if kind > 3:  # GUID lists: objects out of range (4) or near (5).
                    for _ in range(r.read('I')):
                        guid = r.guid()
                        if kind == 4:
                            self.players.pop(guid, None)
                    continue
                guid = r.guid()
                if kind > 1 and r.read('B') == 4:  # A created object that is a player.
                    self.players[guid] = {'fields': {}, 'position': None, 'updated_at': now}
                position = placement(r) if kind else None
                values = fields(r) if kind != 1 else {}
                if guid in self.players:
                    self.players[guid]['fields'].update(values)
                    self.seen(guid, position, now)
        elif opcode == 0xaa:  # SMSG_DESTROY_OBJECT
            self.players.pop(r.read('Q'), None)
        elif opcode in MOVES:
            self.seen(r.guid(), movement(r)[1], now)

    def seen(self, guid, position, now):
        """Note that a tracked player was just observed, and where."""
        if guid in self.players:
            self.players[guid]['updated_at'] = now
            if position:
                self.players[guid]['position'] = position
                if guid == self.guid:
                    self.position = position

    def view(self, guid):
        """What this client knows about a player; None where nothing has been observed."""
        player = self.players.get(guid)
        values = player['fields'] if player else {}
        # Unit fields: 24 health, 25+ power by type, 32 max health, 33+ max power, 59 unit flags.
        field = lambda index: values.get(index, 0) if player else None
        power = field(23) >> 24 & 0xff if player else None  # UNIT_FIELD_BYTES_0 holds the power type.
        return {'guid': str(guid), 'known': player is not None,
                'position': self.position if guid == self.guid else player and player['position'],
                'health': field(24), 'max_health': field(32), 'power_type': power,
                'power': field(25 + power) if player and power < 7 else None,
                'max_power': field(33 + power) if player and power < 7 else None, 'flags': field(59),
                'age_ms': (time.monotonic() - player['updated_at']) * 1000 if player else None, 'fields': values}

    def state(self):
        """Both fighters and the match, as status replies and observations report them."""
        # The server sends only the countdown's length; its end is timed here.
        if self.match['phase'] == 'countdown' and time.monotonic() >= self.starts_at:
            self.match['phase'] = 'fighting'
        opponent = self.match['opponent']
        return {'self': self.view(self.guid), 'opponent': self.view(opponent) if opponent else None,
                'map_id': self.map_id, 'match': dict(self.match)}

    def ready(self):
        """Whether the login state has arrived: position, spells and the fighter's own object."""
        return bool(self.position and self.spells and self.guid in self.players)

    def snapshot(self):
        """One observation for the harness; takes the packets seen since the previous one."""
        with self.lock:
            now = time.monotonic()
            result = dict(self.state(), spells=sorted(self.spells), events=list(self.events),
                          cooldowns={str(spell): max(0, (end - now) * 1000) for spell, end in self.cooldowns.items()})
            self.events.clear()
            return json.loads(json.dumps(result))  # A private copy with JSON types.

    def send(self, opcode, payload=b''):
        """Send one packet through the client; the harness sees it as an outgoing event."""
        self.session.SendPacket(SendPacketRequest(opcode=opcode, payload=payload), timeout=1)
        with self.lock:
            self.events.append({'direction': 'out', 'opcode': opcode, 'payload_hex': payload.hex()})
            if opcode in MOVES:  # The server does not echo this client's own movement.
                r = Reader(payload)
                if r.guid() == self.guid:
                    self.position = movement(r)[1]

    def cast(self, spell, target):
        """Cast a spell on a unit; every cast carries the next counter value."""
        self.casts = (self.casts + 1) % 256
        self.send(0x12e, struct.pack('<BIBI', self.casts, spell, 0, 2) + packed(target))  # CMSG_CAST_SPELL on a unit.

    def execute(self, actions):
        """Send one tick's actions; a malformed action raises from its encoder and ends the match."""
        if not isinstance(actions, list) or len(actions) > 32:
            raise ValueError('tick must return a list of at most 32 actions; return [] to do nothing')
        with self.lock:
            opponent, fighting = self.match['opponent'], self.match['phase'] == 'fighting'
        for action in actions:
            kind, target = action['type'], action.get('target', 'opponent')
            target = self.guid if target == 'self' else opponent if target == 'opponent' else int(target)
            if not fighting and (kind == 'attack' or kind == 'cast' and target != self.guid):
                raise ValueError('Attacks and opponent casts must wait for the duel to start')
            if self.stopped.is_set():  # The match ended while this batch was being sent.
                break
            if kind == 'cast':
                self.cast(action['spell_id'], target)
            elif kind == 'packet':
                self.send(action['opcode'], bytes.fromhex(action.get('payload_hex', '')))
            else:  # CMSG_ATTACKSWING, CMSG_SET_SELECTION and CMSG_ATTACKSTOP
                opcode = {'attack': 0x141, 'target': 0x13d, 'stop_attack': 0x142}[kind]
                self.send(opcode, b'' if kind == 'stop_attack' else struct.pack('<Q', target))

    def halt(self, phase, error=''):
        """Stop calling the harness and forfeit a duel that is still in progress."""
        with self.lock:
            self.match['phase'], self.error, arbiter, self.arbiter = phase, error or self.error, self.arbiter, None
        self.stopped.set()
        if arbiter:
            self.send(0x16d, arbiter)  # CMSG_DUEL_CANCELLED

    def run(self, stopped, context):
        """The harness thread: start once, then tick every 100 ms until stopped or failed."""
        pool = ThreadPoolExecutor(1)  # A callback that overruns is abandoned on this thread.
        try:
            tick, memory = pool.submit(load, context).result(5)
            started = previous = deadline = time.monotonic()
            while not stopped.wait(deadline - time.monotonic()):
                now = time.monotonic()
                observation = dict(self.snapshot(), tick={'index': self.ticks, 'dt_ms': (now - previous) * 1000,
                                                          'elapsed_ms': (now - started) * 1000})
                actions = pool.submit(tick, observation, memory).result(TICK)
                if stopped.is_set():
                    break
                self.execute(actions)
                self.ticks, previous, deadline = self.ticks + 1, now, deadline + TICK
                if deadline < time.monotonic():  # Running late: resume the rhythm from now.
                    deadline = time.monotonic() + TICK
        except BaseException as error:  # Anything the harness raises, SystemExit included.
            if not stopped.is_set():
                late = isinstance(error, TimeoutError)
                self.halt('failed', 'harness callback exceeded its time limit' if late else traceback.format_exc())

    def Prepare(self, request, context):
        """Start the harness against one opponent; an earlier match's loop is stopped first."""
        opponent = int(request['opponent'])
        with self.lock:
            if not self.ready() or not 0 < opponent < 2**64 or opponent == self.guid:
                context.abort(grpc.StatusCode.FAILED_PRECONDITION, 'Prepare needs a ready character and another player GUID')
            self.stopped.set()
            self.stopped = stopped = threading.Event()
            self.match, self.error, self.ticks = {'phase': 'preparing', 'opponent': opponent, 'winner': None}, '', 0
            self.arbiter = self.starts_at = None
            self.events.clear()
            build = os.environ.get('SELECTED_BUILD')  # The selected build's path, from compose.yaml.
            start = {'build': json.load(open('/' + build)) if build else None, 'initial': self.snapshot(), 'tick_ms': 100}
        threading.Thread(target=self.run, args=(stopped, start), daemon=True).start()
        return Empty()

    def Challenge(self, request, context):
        """Send the duel request (spell 7266) to the prepared opponent."""
        with self.lock:
            if self.stopped.is_set() or self.match['phase'] != 'preparing':
                context.abort(grpc.StatusCode.FAILED_PRECONDITION, 'Prepare the harness first')
            self.cast(7266, self.match['opponent'])
        return Empty()

    def Status(self, request, context):
        """What the coordinator polls: the match, both fighters, the tick count and any error."""
        with self.lock:
            reply = Struct()
            reply.update(json.loads(json.dumps(dict(
                self.state(), ready=self.ready(), prepared=not self.stopped.is_set(), tick_ms=100, ticks=self.ticks,
                error=self.error, name=self.name))))
            return reply

    def OnPacket(self, packet, context):
        """Take one subscribed world packet: track it, queue it for the next tick, and follow the duel."""
        op, data = packet.opcode, packet.payload
        try:
            with self.lock:
                self.track(op, data)
                self.events.append({'direction': 'in', 'opcode': op, 'payload_hex': data.hex()})
                opponent = self.match['opponent']
                if op == 0x167 and opponent:  # SMSG_DUEL_REQUESTED: arbiter, challenger.
                    challenger = struct.unpack_from('<Q', data, 8)[0]
                    if challenger in (self.guid, opponent):
                        self.arbiter = data[:8]
                        if challenger == opponent:
                            self.send(0x16c, self.arbiter)  # CMSG_DUEL_ACCEPTED
                elif op == 0x2b7 and opponent:  # SMSG_DUEL_COUNTDOWN
                    self.match['phase'] = 'countdown'
                    self.starts_at = time.monotonic() + struct.unpack('<I', data)[0] / 1000
                elif op == 0x16b and self.name.encode() in data[1:].split(b'\0')[:2]:  # SMSG_DUEL_WINNER: winner, loser.
                    self.match.update(phase='finished', winner=data[1:].split(b'\0')[0].decode())
                    self.arbiter = None
                    self.stopped.set()
                elif op == 0x16a and data == b'\0':  # SMSG_DUEL_COMPLETE without a winner.
                    self.match['phase'] = 'finished'
                    self.stopped.set()
                elif op == 0x130 and struct.unpack_from('<I', data, 1)[0] == 7266:  # SMSG_CAST_FAILED for the duel request.
                    self.match['phase'], self.error = 'failed', 'Duel request rejected: ' + str(data[5])
                    self.stopped.set()
        except (ValueError, IndexError, struct.error, zlib.error) as error:
            self.halt('failed', 'World packet ' + hex(op) + ' decode failed: ' + str(error))
        return Empty()

    def Stop(self, request, context):
        """The before_logout hook: stop the harness and forfeit an unfinished duel."""
        self.halt('finished')
        return Empty()


if __name__ == '__main__':
    # Serve the duel API and the health check the client polls, on the socket the client mounted.
    server = grpc.server(ThreadPoolExecutor(4))
    connector_pb2_grpc.add_DuelServicer_to_server(Duel(), server)
    health_pb2_grpc.add_HealthServicer_to_server(health.HealthServicer(), server)
    server.add_insecure_port('unix:' + os.environ['AGENT_WOW_MODULE_SOCKET'])
    server.start()
    os.chmod(os.environ['AGENT_WOW_MODULE_SOCKET'], 0o666)  # The client connects as another user.
    server.wait_for_termination()
