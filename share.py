"""Shows chosen servers to other devices on this Wi-Fi. They open http://<this PC's name>.local/ (Windows itself answers
to that name on the network), a page with links to those servers, and never need an IP address or a port. They sign in
first, and see only what's shared with them (friends.py).

Most dev servers answer only on this PC (127.0.0.1). So each shared one gets a port of its own on the network, and what
comes in there is passed on to it. The server sees a request from this PC, for localhost: many refuse other names.

Nothing here can start, stop or list anything else. While sharing is off, nothing listens on the network at all."""
import asyncio
import ipaddress
import json
import logging
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from friends import SIGNED_IN, Friend, Friends, Refused
from processes import network_adapters

GUEST_FILE = Path(__file__).parent / "guest.html"
HOST = "0.0.0.0"
PAGE_PORTS = (80, 8080, 8880, 18080)  # 80 needs no port in the address; the others are for when another program has it
PORT_SHIFT = 20000  # a server on 5173 is at 25173 for guests (the same one each time, so a bookmark keeps working)
CHECK = 3.0  # how often to look which shared servers run
HEAD_WAIT = 20.0  # a guest has this long to send its request's headers
HEAD_LIMIT = 64 * 1024
BODY_LIMIT = 4000
COOKIE = "server_manager_guest"  # browsers send it to every port of this PC, so one sign-in opens all shared servers
TRIES, TRY_AGAIN = 5, 60.0  # after this many wrong passwords from one device, it has to wait this long
ASKS, ASK_AGAIN = 5, 600.0  # the same for asking to join
ETHERNET, WIFI = 6, 71  # kinds of network adapter, as Windows numbers them
HOTSPOT = "192.168.137.1"  # this PC's address on its own hotspot

log = logging.getLogger("uvicorn.error")

Headers = list[tuple[str, str]]


@dataclass(frozen=True)
class Shared:
    id: str
    name: str
    port: int  # where it listens on this PC
    address: str = "127.0.0.1"  # or ::1


@dataclass
class Door:
    """A port open to the network: the guest page's, or that of one shared server."""
    server: Shared | None
    port: int
    listening: asyncio.Server
    guests: dict[asyncio.Task, str] = field(default_factory=dict)  # who has it open -> their pass


def pc_name() -> str:
    return socket.gethostname().lower()


def lan_address() -> str | None:
    """This PC's address for other devices nearby: on its own hotspot if that's on, or else on its Wi-Fi or cable. Not a
    VPN's or a virtual machine's."""
    try:
        real = [(kind, address) for kind, address, router in network_adapters()
                if kind in (ETHERNET, WIFI) and near(address) and (router or address == HOTSPOT)]
    except OSError:
        real = []
    addresses = [address for _, address in sorted(real, reverse=True)]  # Wi-Fi first
    out = way_out_address()
    if HOTSPOT in addresses:
        return HOTSPOT
    return out if out in addresses or not addresses else addresses[0]


def way_out_address() -> str | None:
    """The address this PC reaches the internet from (nothing is sent: it only asks which way it would take)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as way_out:
        try:
            way_out.connect(("192.0.2.1", 9))
            address = way_out.getsockname()[0]
        except OSError:
            return None
    return None if address.startswith(("127.", "0.")) else address


def near(address: str) -> bool:
    """Whether it's an address from a local network, so not somebody on the internet."""
    try:
        return ipaddress.ip_address(address).is_private
    except ValueError:
        return False


def known_host(host: str) -> bool:
    """Whether a request is for this PC by its own name or an address. Another website's name that leads here is refused:
    its pages could read the shared servers through the browser of someone on this Wi-Fi (DNS rebinding)."""
    name = host.rpartition(":")[0] if ":" in host else host
    if name.lower().rstrip(".") in (pc_name(), f"{pc_name()}.local", "localhost"):
        return True
    try:
        return bool(ipaddress.IPv4Address(name))
    except ValueError:
        return False


def parse(head: bytes) -> tuple[str, Headers]:
    first, *lines = head.decode("latin-1").removesuffix("\r\n\r\n").split("\r\n")
    headers = []
    for line in lines:
        name, colon, value = line.partition(":")
        if not colon or name != name.strip():
            raise ValueError("not a header")
        headers.append((name, value.strip()))
    return first, headers


def build(first: str, headers: Headers) -> bytes:
    return "\r\n".join([first, *(f"{name}: {value}" for name, value in headers), "", ""]).encode("latin-1")


def value_of(headers: Headers, wanted: str) -> str:
    return next((value for name, value in headers if name.lower() == wanted), "")


def cookies(headers: Headers) -> list[str]:
    return [part.strip() for name, value in headers if name.lower() == "cookie" for part in value.split(";")]


def for_server(headers: Headers, port: int, guest: str) -> Headers:
    """A guest's request as the server gets it: for localhost, as if its page had been opened on this PC. What comes
    from another website still says so. One request per connection, so each one passes through here."""
    here, there = f"http://{value_of(headers, 'host')}", f"http://localhost:{port}"
    upgrade = value_of(headers, "upgrade")
    kept = []
    for name, value in headers:
        low = name.lower()
        if low in ("connection", "keep-alive", "proxy-connection", "forwarded", "cookie", "x-forwarded-for",
                   "x-forwarded-host", "x-forwarded-proto", "x-forwarded-port"):
            continue
        if low == "host":
            value = f"localhost:{port}"
        elif low in ("origin", "referer") and (value == here or value.startswith(here + "/")):
            value = there + value[len(here):]
        kept.append((name, value))
    if own := [cookie for cookie in cookies(headers) if not cookie.startswith(COOKIE + "=")]:
        kept.append(("Cookie", "; ".join(own)))
    return kept + [("X-Forwarded-For", guest), ("Connection", "Upgrade" if upgrade else "close")]


def for_guest(headers: Headers, port: int, host: str) -> Headers:
    """The server's answer as the guest gets it: a redirect to localhost would lead to the guest's own device."""
    kept = []
    for name, value in headers:
        low = name.lower()
        if low in ("connection", "keep-alive"):
            continue
        if low == "location":
            for here in (f"http://localhost:{port}", f"http://127.0.0.1:{port}"):
                if value == here or value.startswith((here + "/", here + "?")):
                    value = f"http://{host}{value[len(here):]}"
        elif low == "set-cookie":
            value = guest_cookie(value)
        kept.append((name, value))
    return kept + [("Connection", "close")]


def guest_cookie(value: str) -> str:
    """Browsers take Secure cookies, and those for "localhost", on this PC only: guests couldn't stay signed in."""
    cookie, *rest = value.split(";")
    kept = []
    for part in rest:
        name, _, setting = part.strip().partition("=")
        name, setting = name.strip().lower(), setting.strip().lower()
        if name in ("secure", "partitioned") or (name == "domain" and setting.lstrip(".") in ("localhost", "127.0.0.1")):
            continue
        kept.append(" SameSite=Lax" if (name, setting) == ("samesite", "none") else part)
    return ";".join([cookie, *kept])


def pass_of(headers: Headers) -> str:
    return next((cookie.partition("=")[2] for cookie in cookies(headers) if cookie.startswith(COOKIE + "=")), "")


def answer(status: str, body: str | bytes, kind: str = "text/plain", extra: Headers = ()) -> bytes:
    body = body.encode() if isinstance(body, str) else body
    return build(f"HTTP/1.1 {status}", [
        ("Content-Type", f"{kind}; charset=utf-8"), ("Content-Length", str(len(body))), ("Cache-Control", "no-store"),
        ("X-Content-Type-Options", "nosniff"), *extra, ("Connection", "close")]) + body


def say(status: str, what: dict, extra: Headers = ()) -> bytes:
    return answer(status, json.dumps(what), "application/json", extra)


class Limit:
    """So many tries per device, then a wait."""

    def __init__(self, tries: int, wait: float):
        self.tries, self.wait = tries, wait
        self.made: dict[str, tuple[int, float]] = {}  # address -> tries, and when the last one was

    def reached(self, address: str) -> bool:
        """Also counts this one, so many at the same moment don't get through."""
        now = time.monotonic()
        self.made = {a: (n, at) for a, (n, at) in self.made.items() if now - at < self.wait}
        count = self.made.get(address, (0, 0.0))[0]
        if count >= self.tries:
            return True
        self.made[address] = count + 1, now
        return False

    def give_back(self, address: str) -> None:
        """Only this one: forgetting them all would let someone sign in as themselves between guesses at others."""
        count, at = self.made.get(address, (0, 0.0))
        if count:
            self.made[address] = count - 1, at


async def pass_on(source: asyncio.StreamReader, target: asyncio.StreamWriter) -> None:
    while data := await source.read(64 * 1024):
        target.write(data)
        await target.drain()


class Sharing:
    def __init__(self, friends: Friends, running: Callable[[set[str]], tuple[list[Shared], set[int]]],
                 asked: Callable[[str], None]):
        self.friends = friends
        self.running = running  # which of these servers (by ID) run now and where, and the ports of all servers
        self.asked = asked  # told the name of someone who asks to join
        self.page: Door | None = None
        self.doors: dict[str, Door] = {}  # server id -> its door
        self.problem: str | None = None
        self.wrong, self.asks = Limit(TRIES, TRY_AGAIN), Limit(ASKS, ASK_AGAIN)
        self.hashing = asyncio.Semaphore(2)  # checking a password is slow and takes memory, on purpose
        self.loop = asyncio.new_event_loop()
        self.loop.set_exception_handler(lambda _, context: log.debug("Sharing: %s", context.get("message")))
        self.busy = asyncio.Lock()

    def start(self) -> None:
        threading.Thread(target=self._run, name="sharing", daemon=True).start()

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self._watch())

    async def _watch(self) -> None:
        while True:
            try:
                await self._update()
            except Exception:
                log.exception("Checking the shared servers failed")
            await asyncio.sleep(CHECK)

    def update(self) -> None:
        """Opens or closes what has changed now, rather than at the next check."""
        asyncio.run_coroutine_threadsafe(self._update(), self.loop).result(15)

    def overview(self) -> dict:
        """For Server Manager's page: what to tell people to open, and who they are."""
        page = self.page
        port = "" if page is None or page.port == 80 else f":{page.port}"
        address = lan_address()
        return {"on": self.friends.on, "problem": self.problem, "url": f"http://{pc_name()}.local{port}/",
                "address_url": f"http://{address}{port}/" if address else None, "friends": self.friends.overview()}

    # ------------------------------------------------ opening and closing
    async def _update(self) -> None:
        async with self.busy:
            await asyncio.to_thread(self.friends.load)  # if it couldn't be read before
            if not self.friends.on:
                for server_id in list(self.doors):
                    self._close(self.doors.pop(server_id))
                if self.page:
                    self._close(self.page)
                self.page = self.problem = None
                return
            try:
                wanted, registered = await asyncio.to_thread(self.running, self.friends.shared())
            except LookupError:  # can't be told now: leave the servers as they are
                wanted, registered = [door.server for door in self.doors.values()], set()
            if self.page and self._unusable(self.page, registered):
                self._close(self.page)
                self.page = None
            for server_id, door in list(self.doors.items()):
                if self._unusable(door, registered):
                    self._close(self.doors.pop(server_id))
            if self.page is None:
                self.page = await self._open(None, [port for port in PAGE_PORTS if port not in registered])
                self.problem = None if self.page else f"Ports {', '.join(map(str, PAGE_PORTS))} are all in use"
            servers = {server.id: server for server in wanted}
            for server_id, door in list(self.doors.items()):
                if servers.get(server_id) != door.server:
                    self._close(self.doors.pop(server_id))
            for server in wanted:
                if server.id not in self.doors:
                    shift = PORT_SHIFT if server.port + PORT_SHIFT < 65536 else -PORT_SHIFT
                    ports = [port for port in (server.port + shift, 0) if port not in registered]  # 0: any free one
                    if door := await self._open(server, ports):
                        self.doors[server.id] = door
            for door in self.doors.values():  # also who has it open already: not theirs any more, or their day is over
                for task, held in list(door.guests.items()):
                    if held and not self._may_open(self.friends.holder(held), door):
                        task.cancel()

    @staticmethod
    def _unusable(door: Door, registered: set[int]) -> bool:
        """Closed by itself (asyncio on Windows does that when someone hangs up while connecting), or on a port that
        one of the servers here needs."""
        return door.port in registered or not any(s.fileno() != -1 for s in door.listening.sockets)

    @staticmethod
    def _may_open(friend: Friend | None, door: Door) -> bool:
        return friend is not None and friend.approved and door.server.id in friend.servers

    async def _open(self, server: Shared | None, ports: list[int]) -> Door | None:
        async def guest(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            task = asyncio.current_task()
            door.guests[task] = ""
            try:
                await self._serve(door, reader, writer)
            except (OSError, ValueError, EOFError, asyncio.LimitOverrunError, asyncio.TimeoutError):
                pass  # it went away, or sent something that isn't a request
            except asyncio.CancelledError:
                pass  # no longer shared
            finally:
                door.guests.pop(task, None)
                writer.close()

        for port in ports:
            try:
                listening = await asyncio.start_server(guest, HOST, port, limit=HEAD_LIMIT)
            except OSError as error:
                log.warning("Couldn't open port %s to the network: %s", port, error)
                continue
            door = Door(server, listening.sockets[0].getsockname()[1], listening)
            return door
        return None

    @staticmethod
    def _close(door: Door) -> None:
        door.listening.close()
        for guest in list(door.guests):  # also who has it open now
            guest.cancel()

    # ------------------------------------------------ guests
    async def _serve(self, door: Door, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        guest = (writer.get_extra_info("peername") or ("",))[0]
        if not near(guest):
            return
        first, headers = parse(await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEAD_WAIT))
        host = value_of(headers, "host")
        if not known_host(host):
            writer.write(answer("403 Forbidden", "This address isn't one of this PC's."))
        elif door.server is None:
            page = await self._page(first, headers, guest, reader)
            writer.write(page.partition(b"\r\n\r\n")[0] + b"\r\n\r\n" if first.startswith("HEAD ") else page)
        elif not self._may_open(self.friends.holder(pass_of(headers)), door):
            writer.write(self._to_page(door, first, headers, host))
        else:
            door.guests[asyncio.current_task()] = pass_of(headers)
            await self._relay(door.server, first, headers, host, guest, reader, writer)
        await writer.drain()

    def _to_page(self, door: Door, first: str, headers: Headers, host: str) -> bytes:
        """For who isn't signed in, or can't open this one: to the guest page, which leads back here once they can."""
        if self.page is None or not first.startswith("GET ") or "text/html" not in value_of(headers, "accept"):
            return answer("401 Unauthorized", "Not shared with you, or not signed in.")
        name = host.rpartition(":")[0] or host
        return answer("302 Found", "", extra=[("Location", f"http://{name}:{self.page.port}/?go={door.port}")])

    async def _page(self, first: str, headers: Headers, guest: str, reader: asyncio.StreamReader) -> bytes:
        method, _, rest = first.partition(" ")
        path = rest.split(" ")[0].split("?")[0]
        if method == "POST" and path in ("/sign-in", "/join", "/sign-out"):
            origin = value_of(headers, "origin")
            if origin and origin != f"http://{value_of(headers, 'host')}":  # a shared server's page, say
                return say("403 Forbidden", {"detail": "Not from this page."})
            if path == "/sign-out":
                return say("200 OK", {}, [("Set-Cookie", f"{COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax")])
            return await self._enter(path == "/join", headers, guest, reader)
        if method not in ("GET", "HEAD"):
            return answer("405 Method Not Allowed", "Only for looking.")
        if path == "/":
            return answer("200 OK", GUEST_FILE.read_bytes(), "text/html", [
                ("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                                            "connect-src 'self'; form-action 'none'; frame-ancestors 'none'")])
        if path == "/list":
            friend = self.friends.holder(pass_of(headers))
            if friend is None:
                return say("401 Unauthorized", {"detail": "Sign in first."})
            if not friend.approved:
                return say("403 Forbidden", {"detail": "Not approved yet.", "name": friend.name})
            servers = sorted(((d.server.name, d.port) for d in self.doors.values() if self._may_open(friend, d)),
                             key=lambda s: s[0].lower())
            return say("200 OK", {"pc": pc_name(), "name": friend.name, "servers": [
                {"name": name, "port": port} for name, port in servers]})
        return answer("404 Not Found", "There's nothing here.")

    async def _enter(self, joining: bool, headers: Headers, guest: str, reader: asyncio.StreamReader) -> bytes:
        """Signing in, or asking to join. That signs them in too: their page moves on once they're approved."""
        limit = self.asks if joining else self.wrong
        length = value_of(headers, "content-length")
        if not length.isdecimal() or int(length) > BODY_LIMIT:
            return say("400 Bad Request", {"detail": "That's too long."})
        body = await asyncio.wait_for(reader.readexactly(int(length)), HEAD_WAIT)
        try:
            given = json.loads(body)
            name, password = given["name"], given["password"]
            if not isinstance(name, str) or not isinstance(password, str):
                raise ValueError("not text")
            (name + password).encode()
        except (ValueError, KeyError, TypeError, RecursionError):
            return say("400 Bad Request", {"detail": "Fill in a name and a password."})
        try:
            if joining:
                self.friends.usable(name, password)  # picking a better one isn't a try
            if limit.reached(guest):
                return say("429 Too Many Requests",
                           {"detail": f"Too many tries. Wait {limit.wait / 60:.0f} min, then try again."})
            async with self.hashing:
                friend = await (asyncio.to_thread(self.friends.ask, name, password, guest) if joining
                                else asyncio.to_thread(self.friends.sign_in, name, password))
        except Refused as reason:
            return say("409 Conflict", {"detail": str(reason)})
        except OSError as error:
            log.warning("Couldn't write friends.json: %s", error)
            return say("500 Internal Server Error", {"detail": "That didn't work on this PC. Try again."})
        if friend is None:
            return say("401 Unauthorized", {"detail": "That name and password don't match."})
        if joining:
            self.asked(friend.name)
        else:
            limit.give_back(guest)
        return say("200 OK", {}, [("Set-Cookie", f"{COOKIE}={self.friends.new_pass(friend)}; Path=/; "
                                                 f"Max-Age={SIGNED_IN}; HttpOnly; SameSite=Lax")])

    async def _relay(self, server: Shared, first: str, headers: Headers, host: str, guest: str,
                     reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            from_server, to_server = await asyncio.open_connection(server.address, server.port, limit=HEAD_LIMIT)
        except OSError:
            writer.write(answer("502 Bad Gateway", f"{server.name} isn't running right now."))
            return
        try:
            to_server.write(build(first, for_server(headers, server.port, guest)))
            ways = [asyncio.create_task(pass_on(reader, to_server)),
                    asyncio.create_task(self._answers(server.port, host, from_server, writer))]
            try:  # until the server has answered, or the guest is gone
                await asyncio.wait(ways, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for way in ways:
                    way.cancel()
                await asyncio.gather(*ways, return_exceptions=True)
        finally:
            to_server.close()

    @staticmethod
    async def _answers(port: int, host: str, from_server: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while True:
            first, headers = parse(await from_server.readuntil(b"\r\n\r\n"))
            status = first.split(" ")[1]
            if status == "101" or not status.startswith("1"):
                break
            writer.write(build(first, headers))  # e.g. 100 Continue: the real answer follows
        # 101: from here on it's a WebSocket, which Vite and the like reload the page through
        writer.write(build(first, headers if status == "101" else for_guest(headers, port, host)))
        await writer.drain()
        await pass_on(from_server, writer)
