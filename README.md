# Server Manager

A local dashboard to register, monitor, start, and stop other local Windows servers from one page.

## Prerequisites

- **Windows 10/11** — it starts servers with `cmd`, stops them with `taskkill`, and asks Windows itself which program listens on which port, so it's Windows-only.
- **Python 3.10 or later**, with `python` and `pip` available on your `PATH`. Check with:
  ```
  python --version
  ```
- Each server you plan to register needs its own working `start.bat` (or similar) that you'd normally double-click to run it manually.

## Setup

Clone the repo, then from the project folder run:

```
setup.bat
```

This creates a `venv` and installs the dependencies from `requirements.txt` (`fastapi`, `uvicorn`). Run this once, the first time only.

## Run

```
start.bat
```

Opens a console window running the dashboard and launches your browser to `http://localhost:8770` once it's ready (if it's already running in the background, it just opens the page). On first run, `servers.json` is created empty — add your servers with the **Add a server** form below the list (name, full path to their `.bat` file, port).

Each server shows in words where it runs (or why it doesn't), with **Open** while it runs and the one of **Start** / **Stop** that applies. Its **⋯** menu has **Edit**, **Include in Start all** (servers left out show "Not in Start all") and **Remove**, which asks first and only takes it off the list: a running server keeps running and its files stay. The page looks like Windows 11 Settings, like Friday's control panel; the **Friday** button at the top opens that panel (http://127.0.0.1:8769).

To stop the dashboard itself, close the "Server Manager" console window it opened, or `Ctrl+C` inside it.

## Terminals

Servers started here run in hidden terminals: nothing on screen or in the taskbar. The **Terminals** page lists them, with **Show** (opens the real window; **Bring to front** once it's open), **Hide** and **Close**. Closing a terminal, there or with its window's X, stops what runs in it.

- A terminal with nothing running in it any more closes by itself, and Stop closes all of a server's terminals.
- When a server stops with an error, you get a Windows notification and a notice on the page. Its terminal is kept, hidden, for 12 hours so you can read the message, or until you close it or the server runs again.
- When nothing answers on a server's port 2 minutes after Start, a notification and a notice say so: it may still be building, or its terminal is waiting for a key.
- Only terminals of servers started here are listed, hidden or closed. Any other terminal is left alone, including one where you ran a `start.bat` yourself. (A terminal that a server's own program opens belongs to that server, and ends with it.)
- If a `start.bat` opens a window of its own (`start "Backend" cmd /k ...`), that one can flash up for a moment before it's hidden.

## Show servers to friends on your Wi-Fi

On the **Friends** page, **Turn on** sharing. Then tell people on the same Wi-Fi to open **`<this PC's name>.local/`** (the page shows the exact address, like `my-laptop.local/`, and this PC's IP address for devices that can't find that name), or let them scan the QR code. Nobody needs an IP address or a port.

1. A new friend chooses **Ask to join** there, with a name and a password of their own. You get a Windows notification.
2. On the **Friends** page, **Approve…** them and tick the servers they can open. Their page then shows those, whenever they run.
3. Later, **Choose servers** changes that and **Remove** takes everything back. Both work right away, also for who has a server open.

- A sign-in lasts a day; then they enter the same name and password again. Whoever forgot theirs: remove them, and they ask to join again.
- Friends can do anything in a server you share that you can: apps that ask no login on this PC ask none of them either. So leave out what posts to your accounts or runs commands. They can't see, start or stop anything else, and never reach this page.
- Servers that answer only on this PC work too, without changing them: Server Manager passes the connection on. One that moved to another port isn't shown until it's back on its own.
- Sharing stays on, also on other networks and after a restart, until you **Turn off**. Friends are kept. While it's off, nothing is open to the network.
- It needs a Wi-Fi where devices can reach each other. Many office, college and guest networks block that; your PC's own hotspot works instead.
- Windows Firewall has to let Python in on that kind of network (Public or Private); Windows asks the first time.
- It's plain `http`: on a Wi-Fi without a password, others nearby could read what's sent, passwords too. And browsers don't give a shared app a friend's camera or microphone. An app with `localhost` written into its own page only partly works for them.

## Run in the background at sign-in

```
powershell -ExecutionPolicy Bypass -File install_autostart.ps1
```

Makes a scheduled task, "Server Manager", that runs `autostart.py` with `pythonw.exe` when you sign in: Server Manager runs with no window and no browser tab, and starts again after a few seconds if it stops. Its output goes to `server.log`. Undo with `Unregister-ScheduledTask -TaskName "Server Manager" -Confirm:$false`.

## How it works

- Data is stored in a flat `servers.json` file (gitignored — it's local, machine-specific data, not part of the app).
- **Whose port is it**: a server's folder is the folder holding its `.bat`. For each program listening on a port, `processes.py` looks at it and its parent processes: a venv's `python.exe` inside a server's folder, `node` running a script from its `node_modules`, a `cmd` whose command line names the folder, or a program whose current folder is inside it, makes it that server's. (So a program you start some other way from inside a server's folder, on its port or one of the 20 above it, counts as that server too.) The `.bat` usually starts the server in a new console and exits, so the port and that chain are the only handles left on "the real running server".
- **Status**, polled every ~3s: *running* (a program from its folder listens on its port), *running on another port instead* (it moved, e.g. because its port was taken: found on one of the 20 ports above its own, where dev servers like Vite move; other programs run from its folder, like a Codex session on a random high port, don't count), *port in use by …* (another program holds its port: a registered server by name, otherwise the program and the folder it seems to run from), *starting* (started from here in the last 30 seconds, or its `.bat` is still at work, and not listening yet), or stopped.
- **Start**: closes what's left of the server's earlier terminals, then launches the registered `.bat` file (through `run_server.cmd`, which keeps the window when it ends with an error) as an independent process in a hidden terminal, detached from the dashboard. Refused while it runs, while it's starting, and while another program holds its port (the API's `{"replace": true}` stops that program first; `{"anyway": true}` starts it regardless, for a dev server that moves to the next free port).
- **Stop** (also while it's starting): kills (`taskkill /F /T`) only that server's own programs listening on its port (or where it moved); never a program from elsewhere that happens to hold its port. It also closes the terminals the server was started in here, with whatever else runs in them; never a terminal Server Manager didn't start. Then it checks, 3 seconds later, that none of them listens any more; if one still does (Windows refused to end it, or something started it again), Stop answers "still running on port …" instead of OK.
- **Friends** (`friends.py`, `share.py`, `guest.html`, `qr.py`): their page is on port 80 (8080, 8880 or 18080 if that's taken). Each server shared with someone gets a port of its own on the network, its port + 20000, and what a signed-in friend sends there is passed on to it as a request for `localhost`, because most dev servers answer only that. Only requests from local addresses, for this PC's own name or an IP address, get through. Names, password hashes (scrypt) and who can open what are in `friends.json` (gitignored).
- **Terminals** (`terminals.py`): each one's `cmd` is written down in `terminals.json` (gitignored) by process ID and start time, so it's still known after Server Manager restarts. A window counts as opened by a `start.bat` only when its `cmd` was started by one of those. "Nothing running" means that for 5 seconds the `cmd` has had no program under it (a browser it opened doesn't count) and did no work itself, and that nothing else is attached to its window. It then closes if its server has answered, or if it was ended with Ctrl+C; otherwise it counts as stopped with an error (or, when there is no error code, as "stopped, or is waiting for a key": from outside those look the same).
- **Open**: shown only while the server runs; opens `http://localhost:<port>/` in a new tab (the port it moved to, if it did).

## Security

This tool has **no authentication** and will execute any local file path you register, on request, over HTTP. That's intentional — it's meant to be a trusted, single-user, localhost-only tool. This is only safe as long as:

- It stays bound to `127.0.0.1` (see the comment in `main.py`). **Never** change the host to `0.0.0.0` and never expose this via a tunnel (e.g. Cloudflare Tunnel), reverse proxy, or port-forward. Doing so would let anyone on the internet start/stop/remove arbitrary processes on your machine.
- You only register `.bat` paths you trust.

It also refuses requests whose `Host` isn't `127.0.0.1:8770` / `localhost:8770`, or that come from another site's page (`Origin`), so websites you visit can't reach it (DNS rebinding) or send it requests.
