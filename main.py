import json
import logging
import os
import threading
import time
import uuid
from collections import defaultdict
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel

import qr
from friends import Friends
from processes import Holder, Ports, folder_key, kill, way_to, write_json
from share import Shared, Sharing
from terminals import Terminals, notify

BASE_DIR = Path(__file__).parent
SERVERS_FILE = BASE_DIR / "servers.json"
INDEX_FILE = BASE_DIR / "index.html"
PORT = 8770  # not 8002: common dev ports would clash with the servers this manages
START_WAIT = 30.0  # a started server counts as "starting" this long, and for as long as its start.bat is at work
FREE_WAIT = 10.0  # after stopping whatever held a port, how long to wait for the port to be free
STOP_CHECK = 3.0  # after stopping a server, check this long later that it's really gone from its ports
MOVE_WINDOW = 20  # a server found listening up to this far above its port has moved there

app = FastAPI()
last_up: dict[str, bool] = {}  # server id -> whether it ran, the last time that could be told
servers_lock = threading.RLock()  # held while reading or changing servers.json: requests run at the same time
changing: defaultdict[str, threading.Lock] = defaultdict(threading.Lock)  # server id -> held while it starts or stops
starting: dict[str, float] = {}  # server id -> until when it counts as starting


@app.middleware("http")
async def only_this_pc(request: Request, call_next):
    # The API starts and kills programs, so only this page (and programs on this PC) may use it: the Host check stops
    # other websites reaching it through DNS rebinding, the Origin check stops them sending it requests.
    ours = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
    origin = request.headers.get("origin")
    if request.headers.get("host") not in ours or (origin is not None and origin.split("://", 1)[-1] not in ours):
        return JSONResponse({"detail": "not allowed"}, status_code=403)
    return await call_next(request)


def seed_servers_file():
    if SERVERS_FILE.exists():
        return
    SERVERS_FILE.write_text(json.dumps([], indent=2))


def load_servers():
    with servers_lock:
        if not SERVERS_FILE.exists():
            return []
        try:
            servers = json.loads(SERVERS_FILE.read_text(encoding="utf-8-sig"))
            if not isinstance(servers, list) or not all(
                    isinstance(s, dict) and {"id", "name", "start_script", "port"} <= s.keys() for s in servers):
                raise ValueError("it isn't a list of servers")
        except ValueError as error:  # left as it is, to be repaired
            raise HTTPException(status_code=500, detail=f"servers.json can't be read: {error}")
        return servers


def save_servers(servers):
    with servers_lock:
        write_json(SERVERS_FILE, servers)


def server_folder(server) -> str:
    return os.path.dirname(server["start_script"])


def look(servers) -> Ports:
    return Ports([server_folder(s) for s in servers])


def describe(holder: Holder, servers) -> dict:
    """Who holds a port, for the page and for Friday: a registered server by name, or a program and its folder."""
    names = [s["name"] for s in servers if folder_key(server_folder(s)) == holder.folder]
    return {"pid": holder.pid, "program": holder.name, "server": names[0] if names else None,
            "folder": holder.hint}


def own_ports(server, servers, ports: Ports) -> dict[int, list[int]]:
    """port -> process IDs of the programs from this server's folder listening on its port, or just above it (where
    dev servers move when theirs is taken: Vite 5173 -> 5174). Other programs run from the folder (a Codex or test
    session, on a random high port) don't count, nor do the ports of other servers registered from the same folder."""
    key = folder_key(server_folder(server))
    theirs = {s["port"] for s in servers if s["id"] != server["id"] and folder_key(server_folder(s)) == key}
    return {port: pids for port, pids in ports.ports_of(server_folder(server)).items()
            if port == server["port"] or (server["port"] < port <= server["port"] + MOVE_WINDOW and port not in theirs)}


def server_status(server, servers, ports: Ports) -> dict:
    """running: a program from its folder listens on its port. other_port: one listens, but only elsewhere (it moved,
    e.g. because its port was taken). port_taken: another program holds its port. starting: started from here in the
    last START_WAIT seconds or its start.bat still at work, not listening yet. stopped: none of these."""
    own = own_ports(server, servers, ports)
    others = [h for h in ports.holders(server["port"]) if h.folder != folder_key(server_folder(server))]
    if server["port"] in own:
        state = "running"
        starting.pop(server["id"], None)
    elif own:
        state = "other_port"
        starting.pop(server["id"], None)
    elif others:
        state = "port_taken"
    elif ((starting.get(server["id"], 0) > time.monotonic() and not terminals.stopped_with_error(server["id"]))
          or terminals.starting(server["id"])):
        state = "starting"
    else:
        state = "stopped"
        starting.pop(server["id"], None)
    return {"state": state, "running": state in ("running", "other_port"), "ports": list(own),
            "holder": describe(others[0], servers) if others else None}


def holder_text(holder: dict) -> str:
    if holder["server"]:
        return holder["server"]
    return holder["program"] + (f" from {holder['folder']}" if holder["folder"] else "")


def server_up(server_id: str) -> bool:
    try:
        servers = load_servers()
    except HTTPException:
        return last_up.get(server_id, False)
    server = next((s for s in servers if s["id"] == server_id), None)
    last_up[server_id] = server is not None and server_status(server, servers, look(servers))["running"]
    return last_up[server_id]


def running_servers(ids: set[str]) -> tuple[list[Shared], set[int]]:
    """Which of these run now, and where, for share.py; and the ports of all servers, which it leaves alone. Only on
    their own port: what else runs from the folder just above it could be something never meant for others."""
    try:
        servers = load_servers()
    except HTTPException as error:
        raise LookupError(error.detail)
    registered = {s["port"] for s in servers}
    if not ids:
        return [], registered
    ports = look(servers)
    running = []
    for server in (s for s in servers if s["id"] in ids):
        port = server["port"]
        pids = own_ports(server, servers, ports).get(port)
        address = way_to(port, pids) if pids and port != PORT else None  # never this page: it starts and stops programs
        if address:
            running.append(Shared(server["id"], server["name"], port, address))
    return running, registered


def asked_to_join(name: str) -> None:
    threading.Thread(target=notify, daemon=True, args=(
        f"{name} asks to join", "Click to open Server Manager and choose what they can open.",
        f"http://localhost:{PORT}/#friends-page")).start()


terminals = Terminals(server_up, f"http://localhost:{PORT}/#terminals-page")
friends = Friends(BASE_DIR / "friends.json")
sharing = Sharing(friends, running_servers, asked_to_join)


class ServerCreate(BaseModel):
    name: str
    start_script: str
    port: int


class EnabledUpdate(BaseModel):
    enabled: bool


class FriendUpdate(BaseModel):
    servers: list[str]  # the IDs of those they can open


class StartOptions(BaseModel):
    replace: bool = False  # stop whatever else holds the port first
    anyway: bool = False  # start although another program holds the port (a dev server may move to the next one)


seed_servers_file()


def checked(server: ServerCreate) -> ServerCreate:
    """What adding or editing a server accepts: a name (trimmed), the full path of an existing start.bat, a port."""
    name = server.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="name is empty")
    if not os.path.isabs(server.start_script):
        raise HTTPException(status_code=400, detail="start_script must be a full path")
    if not os.path.isfile(server.start_script):
        raise HTTPException(status_code=400, detail="start_script path does not exist")
    if not 1 <= server.port <= 65535:
        raise HTTPException(status_code=400, detail="port must be 1-65535")
    return server.model_copy(update={"name": name})


@app.get("/servers")
def list_servers():
    servers = load_servers()
    ports = look(servers)
    return [
        {**s, "enabled": s.get("enabled", True), **server_status(s, servers, ports)}
        for s in servers
    ]


@app.post("/servers")
def add_server(server: ServerCreate):
    server = checked(server)
    new_server = {
        "id": str(uuid.uuid4()),
        "name": server.name,
        "start_script": server.start_script,
        "port": server.port,
        "enabled": True,
    }
    with servers_lock:
        save_servers(load_servers() + [new_server])
    return new_server


@app.patch("/servers/{server_id}/enabled")
def set_enabled(server_id: str, body: EnabledUpdate):
    with servers_lock:
        servers = load_servers()
        existing = next((s for s in servers if s["id"] == server_id), None)
        if existing is None:
            raise HTTPException(status_code=404, detail="server not found")
        existing["enabled"] = body.enabled
        save_servers(servers)
    return existing


@app.get("/sharing")
def sharing_overview():
    return sharing.overview()


@app.post("/sharing/{state}")
def turn_sharing(state: Literal["on", "off"]):
    friends.turn(state == "on")
    sharing.update()
    return {"ok": True}


@app.get("/sharing/qr.svg")
def sharing_code():
    address = sharing.overview()["address_url"]
    if address is None:
        raise HTTPException(status_code=404, detail="this PC isn't on a network")
    return Response(qr.svg(address), media_type="image/svg+xml", headers={"Cache-Control": "no-store"})


@app.put("/friends/{friend_id}")
def update_friend(friend_id: str, body: FriendUpdate):
    known = {s["id"] for s in load_servers()}
    if not friends.allow(friend_id, [server_id for server_id in body.servers if server_id in known]):
        raise HTTPException(status_code=404, detail="that friend isn't here any more")
    sharing.update()
    return {"ok": True}


@app.delete("/friends/{friend_id}")
def remove_friend(friend_id: str):
    if not friends.remove(friend_id):
        raise HTTPException(status_code=404, detail="that friend isn't here any more")
    sharing.update()
    return {"ok": True}


@app.put("/servers/{server_id}")
def update_server(server_id: str, server: ServerCreate):
    server = checked(server)
    with servers_lock:
        servers = load_servers()
        existing = next((s for s in servers if s["id"] == server_id), None)
        if existing is None:
            raise HTTPException(status_code=404, detail="server not found")
        existing["name"] = server.name
        existing["start_script"] = server.start_script
        existing["port"] = server.port
        save_servers(servers)
    return existing


@app.delete("/servers/{server_id}")
def remove_server(server_id: str):
    with servers_lock:
        servers = load_servers()
        filtered = [s for s in servers if s["id"] != server_id]
        if len(filtered) == len(servers):
            raise HTTPException(status_code=404, detail="server not found")
        save_servers(filtered)
    friends.forget_server(server_id)
    sharing.update()
    starting.pop(server_id, None)
    return {"ok": True}


@app.post("/servers/{server_id}/start")
def start_server(server_id: str, options: StartOptions | None = None):
    with changing[server_id]:  # two at once would both find it stopped
        return start_now(server_id, options)


def end_programs(pids: list[int], server_ids: set[str]) -> None:
    """Ends these programs, and the terminals these servers were started in here, with whatever else runs in them. The
    terminals first: their server's end isn't an error then."""
    for server_id in server_ids | {terminals.server_with(pid) for pid in pids} - {None}:
        terminals.close_server(server_id)
    for pid in pids:
        kill(pid)


def start_now(server_id: str, options: StartOptions | None):
    servers = load_servers()
    server = next((s for s in servers if s["id"] == server_id), None)
    if server is None:
        raise HTTPException(status_code=404, detail="server not found")

    start_script = server["start_script"]
    if not os.path.isfile(start_script):
        raise HTTPException(status_code=400, detail="start_script path no longer exists")

    status = server_status(server, servers, look(servers))
    if status["state"] == "running":
        raise HTTPException(status_code=409, detail=f"already running on port {server['port']}")
    if status["state"] == "other_port":
        raise HTTPException(status_code=409, detail="already running, on port "
                            + ", ".join(str(p) for p in status["ports"]))
    if status["state"] == "starting":
        raise HTTPException(status_code=409, detail="already starting")
    if status["state"] == "port_taken" and not (options and options.anyway):
        if not (options and options.replace):
            raise HTTPException(status_code=409,
                                detail=f"port {server['port']} is in use by {holder_text(status['holder'])}")
        ports = look(servers)
        if os.getpid() in ports.listening.get(server["port"], ()):
            raise HTTPException(status_code=409, detail=f"port {server['port']} is Server Manager's own")
        end_programs([holder.pid for holder in ports.holders(server["port"])],
                     {s["id"] for s in servers if server["port"] in own_ports(s, servers, ports)})
        deadline = time.monotonic() + FREE_WAIT
        while look(servers).holders(server["port"]) and time.monotonic() < deadline:
            time.sleep(0.5)
        if look(servers).holders(server["port"]):
            raise HTTPException(status_code=409, detail=f"port {server['port']} is still in use after stopping "
                                                        f"{holder_text(status['holder'])}")

    terminals.start(server)
    starting[server_id] = time.monotonic() + START_WAIT
    return {"ok": True}


@app.post("/servers/{server_id}/stop")
def stop_server(server_id: str):
    with changing[server_id]:
        return stop_now(server_id)


def stop_now(server_id: str):
    servers = load_servers()
    server = next((s for s in servers if s["id"] == server_id), None)
    if server is None:
        raise HTTPException(status_code=404, detail="server not found")

    starting.pop(server_id, None)
    ports = look(servers)
    status = server_status(server, servers, ports)
    if not status["running"] and terminals.working(server_id):  # still starting, or what's left of it
        terminals.close_server(server_id)
        return {"ok": True}
    if not status["running"]:
        if status["state"] == "port_taken":
            raise HTTPException(status_code=409, detail=f"not running: port {server['port']} is in use by "
                                                        f"{holder_text(status['holder'])}, not by {server['name']}")
        raise HTTPException(status_code=400, detail="no process listening on port")

    # Only this server's own programs, on whichever ports they listen
    pids = sorted({pid for pids in own_ports(server, servers, ports).values() for pid in pids})
    end_programs(pids, {server_id})

    # Check it really stopped: a few seconds later, none of it listens any more
    time.sleep(STOP_CHECK)
    still = own_ports(server, servers, look(servers))
    if still:
        raise HTTPException(status_code=409, detail=f"still running on port {', '.join(map(str, sorted(still)))}, "
                                                    f"{STOP_CHECK:g} seconds after Stop")
    return {"ok": True}


@app.get("/terminals")
def list_terminals():
    return terminals.overview()


@app.post("/terminals/hide-all")
def hide_all_terminals():
    return {"ok": True, "left": terminals.hide_all()}


def terminal_done(done: bool | None, problem: str = "") -> dict:
    if done is None:
        raise HTTPException(status_code=404, detail="that terminal is closed already")
    if not done:
        raise HTTPException(status_code=409, detail=problem)
    return {"ok": True}


@app.post("/terminals/{terminal_id}/show")
def show_terminal(terminal_id: str):
    return terminal_done(terminals.show(terminal_id), "it has no window to show")


@app.post("/terminals/{terminal_id}/hide")
def hide_terminal(terminal_id: str):
    return terminal_done(terminals.hide(terminal_id), "its window can't be hidden: another terminal is a tab in it")


@app.post("/terminals/{terminal_id}/close")
def close_terminal(terminal_id: str):
    server_id = terminals.server_of(terminal_id)
    done = terminal_done(terminals.close(terminal_id) or None)
    if server_id and not terminals.working(server_id):
        starting.pop(server_id, None)
    return done


@app.get("/")
def index():
    return FileResponse(INDEX_FILE)


if __name__ == "__main__":
    import uvicorn

    terminals.watch()
    sharing.start()
    # The page asks every 3 seconds: in the log, that would push out what matters
    logging.getLogger("uvicorn.access").addFilter(
        lambda r: not (r.args[1] == "GET" and r.args[2] in ("/servers", "/terminals", "/sharing") and r.args[4] == 200))

    # host must stay 127.0.0.1 — this API can launch/kill arbitrary local
    # processes with no authentication. Never bind to 0.0.0.0 or expose via
    # a tunnel/port-forward. (What other devices may see is share.py's: links
    # to the servers each friend may open, on ports of its own.)
    uvicorn.run(app, host="127.0.0.1", port=PORT)
