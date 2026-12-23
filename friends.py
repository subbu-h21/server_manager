"""The people who may open servers from their own devices (share.py). They ask to join with a name and a password of
their own. Server Manager's page approves them and picks which servers each one can open."""
import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
import time
import unicodedata
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path

from processes import write_json

SIGNED_IN = 24 * 3600  # seconds a sign-in lasts; then the name and password are asked again
ASKING = 20  # so many can wait for an answer at once
NAME_LENGTH, SHORTEST, LONGEST = 30, 8, 200  # of a name, and of a password

log = logging.getLogger("uvicorn.error")


class Refused(Exception):
    """Why someone can't join, in words for them."""


@dataclass
class Friend:
    id: str
    name: str
    salt: str
    hash: str
    asked_at: float
    address: str  # the device they asked from
    approved: bool = False
    servers: list[str] = field(default_factory=list)  # the IDs of those they can open
    signed_in_at: float | None = None


def hashed(password: str, salt: str) -> str:
    return hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2 ** 14, r=8, p=1).hex()


def same_name(name: str) -> str:
    return unicodedata.normalize("NFKC", name).casefold()


class Friends:
    def __init__(self, file: Path):
        self.file = file
        self.lock = threading.RLock()
        self.on = False  # whether other devices can reach this PC's guest page at all
        self.secret = secrets.token_hex(32)
        self.people: dict[str, Friend] = {}
        self.unread = True  # the file is there but can't be opened now: nothing is written over it until it's read
        self.load()

    def load(self) -> None:
        with self.lock:
            if self.unread:
                self._load()

    def _load(self) -> None:
        try:
            saved = json.loads(self.file.read_text(encoding="utf-8"))
            known = {f.name for f in fields(Friend)}
            people = [Friend(**{k: v for k, v in entry.items() if k in known}) for entry in saved["friends"]]
            if not all(isinstance(f.servers, list) and isinstance(f.hash, str) and f.approved in (True, False)
                       for f in people) or len(saved["secret"]) < 32:
                raise ValueError("something in it isn't right")
            self.on, self.secret, self.people = saved["on"] is True, saved["secret"], {f.id: f for f in people}
        except FileNotFoundError:
            pass
        except OSError as error:  # a backup or virus scanner has it: share.py tries again
            log.warning("friends.json can't be opened, trying again: %s", error)
            return
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            aside = self.file.with_name("friends.damaged.json")
            log.warning("friends.json can't be read, starting without friends (kept as %s): %s", aside.name, error)
            try:
                os.replace(self.file, aside)
            except OSError:
                pass
        self.unread = False

    def _save(self) -> None:
        if self.unread:
            raise OSError("friends.json hasn't been read yet")
        write_json(self.file, {"on": self.on, "secret": self.secret,
                               "friends": [asdict(f) for f in self.people.values()]})

    @contextmanager
    def _changing(self):
        """Saves what's changed inside. If that fails, nothing has changed: a removed friend can't come back later."""
        with self.lock:
            before = self.on, {f.id: replace(f, servers=list(f.servers)) for f in self.people.values()}
            try:
                yield
                self._save()
            except OSError:
                self.on, self.people = before
                raise

    # ------------------------------------------------ from Server Manager's page
    def turn(self, on: bool) -> None:
        with self._changing():
            self.on = on

    def allow(self, friend_id: str, servers: list[str]) -> bool:
        """Approves them, if they still wait for that, and sets what they can open: this and nothing else."""
        with self.lock:
            if friend_id not in self.people:
                return False
            with self._changing():
                friend = self.people[friend_id]
                friend.approved, friend.servers = True, list(dict.fromkeys(servers))
            return True

    def remove(self, friend_id: str) -> bool:
        with self.lock:
            if friend_id not in self.people:
                return False
            with self._changing():
                del self.people[friend_id]
            return True

    def forget_server(self, server_id: str) -> None:
        with self.lock:
            having = [f for f in self.people.values() if server_id in f.servers]
            if having:
                with self._changing():
                    for friend in having:
                        friend.servers.remove(server_id)

    def shared(self) -> set[str]:
        with self.lock:
            return {server_id for f in self.people.values() if f.approved for server_id in f.servers}

    def overview(self) -> list[dict]:
        with self.lock:
            return [{k: v for k, v in asdict(f).items() if k not in ("salt", "hash")}
                    for f in sorted(self.people.values(), key=lambda f: (f.approved, same_name(f.name)))]

    # ------------------------------------------------ from their devices
    def _named(self, name: str) -> Friend | None:
        return next((f for f in self.people.values() if same_name(f.name) == same_name(name)), None)

    @staticmethod
    def usable(name: str, password: str) -> str:
        """The name as it's kept, if both will do."""
        name = " ".join(unicodedata.normalize("NFC", name).split())
        if not name or len(name) > NAME_LENGTH or not name.isprintable():
            raise Refused(f"Pick a name of up to {NAME_LENGTH} letters.")
        if not SHORTEST <= len(password) <= LONGEST:
            raise Refused(f"Pick a password of at least {SHORTEST} characters.")
        return name

    def ask(self, name: str, password: str, address: str) -> Friend:
        name = self.usable(name, password)
        salt = secrets.token_hex(16)
        friend = Friend(str(uuid.uuid4()), name, salt, hashed(password, salt), time.time(), address)
        with self.lock:
            if self._named(name):
                raise Refused("That name is taken. If it's you, sign in instead.")
            if sum(not f.approved for f in self.people.values()) >= ASKING:
                raise Refused("Too many people are waiting to join. Try again later.")
            with self._changing():
                self.people[friend.id] = friend
        return friend

    def sign_in(self, name: str, password: str) -> Friend | None:
        with self.lock:
            friend = self._named(" ".join(name.split()))
        # As much work for an unknown name, so the time it takes doesn't tell which names exist
        given = hashed(password[:LONGEST + 1], friend.salt if friend else "00" * 16)
        if friend is None or not hmac.compare_digest(given, friend.hash):
            return None
        with self.lock:
            if friend.id not in self.people:
                return None
            friend.signed_in_at = time.time()
            try:
                self._save()
            except OSError as error:  # only the time of this sign-in is lost
                log.warning("Couldn't write friends.json: %s", error)
        return friend

    def _signature(self, friend: Friend, until: str) -> str:
        return hmac.new(self.secret.encode(), f"{friend.id}.{until}.{friend.hash}".encode(), hashlib.sha256).hexdigest()

    def new_pass(self, friend: Friend) -> str:
        """What their browser holds while signed in: who, and until when, signed so neither can be changed."""
        until = str(int(time.time()) + SIGNED_IN)
        return f"{friend.id}.{until}.{self._signature(friend, until)}"

    def holder(self, value: str) -> Friend | None:
        """Whose pass this is, if it's still good. They may be waiting for approval."""
        friend_id, _, rest = value.partition(".")
        until, _, signature = rest.partition(".")
        with self.lock:
            friend = self.people.get(friend_id)
        if (friend and until.isdecimal() and until.isascii() and len(until) < 12 and int(until) > time.time()
                and hmac.compare_digest(signature.encode(), self._signature(friend, until).encode())):
            return friend
        return None
