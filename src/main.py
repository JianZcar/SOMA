import asyncio
import os
import socket
import subprocess
import time
import xml.etree.ElementTree as ET
from typing import Dict
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, UploadFile, File
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware

# --- CONFIG ---
SIM_DELAY = 10
MAX_SLOTS = 6
VNC_BASE_PORT = 5900
WEB_BASE_PORT = 6000
NOVNC_PATH = "/usr/share/novnc"

slot_locks = {i: asyncio.Lock() for i in range(1, MAX_SLOTS + 1)}
ACTIVE_SLOTS: Dict[int, dict] = {}  # persistent VNC processes for each slot


def is_port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def wait_for_port_bound(port: int, timeout: float = 5.0) -> bool:
    start = time.time()
    while time.time() - start < timeout:
        if not is_port_free(port):
            return True
        time.sleep(0.2)
    return False


def wait_for_display_socket(display: int, timeout: float = 5.0) -> bool:
    socket_path = f"/tmp/.X11-unix/X{display}"
    start = time.time()
    while time.time() - start < timeout:
        if os.path.exists(socket_path):
            return True
        time.sleep(0.2)
    return False


def kill_processes_by_pattern(patterns):
    for pattern in patterns:
        subprocess.run(f"pkill -9 -f '{pattern}'",
                       shell=True, stderr=subprocess.DEVNULL)


def start_vnc_stack(slot_id: int) -> int:
    """Start Xvfb, x11vnc, websockify for a slot. Returns web_port."""
    display = f":{slot_id}"
    vnc_port = VNC_BASE_PORT + slot_id
    web_port = WEB_BASE_PORT + slot_id

    # If already running, just return the existing web_port
    if slot_id in ACTIVE_SLOTS:
        return ACTIVE_SLOTS[slot_id]["web_port"]

    # Ensure ports are free before starting (in case of leftover from crash)
    for port in [vnc_port, web_port]:
        if not is_port_free(port):
            # Try to kill whatever is holding the port
            subprocess.run(f"fuser -k {port}/tcp",
                           shell=True, stderr=subprocess.DEVNULL)
            time.sleep(1)
            if not is_port_free(port):
                raise RuntimeError(
                    f"Port {port} still in use, cannot start VNC stack")

    # Xvfb
    xvfb_proc = None
    for attempt in range(3):
        proc = subprocess.Popen(
            ["Xvfb", display, "-screen", "0", "1280x720x24"],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
        )
        if wait_for_display_socket(slot_id, timeout=3.0):
            xvfb_proc = proc
            break
        proc.terminate()
        proc.wait(timeout=2)
        time.sleep(1)
    if xvfb_proc is None:
        raise RuntimeError(f"Xvfb failed to start for slot {slot_id}")

    # x11vnc
    x11vnc_env = os.environ.copy()
    x11vnc_env.pop("WAYLAND_DISPLAY", None)
    x11vnc_env["XDG_SESSION_TYPE"] = "x11"
    x11vnc_env.pop("DISPLAY", None)

    x11vnc_proc = subprocess.Popen(
        ["x11vnc", "-display", display, "-forever", "-shared",
         "-rfbport", str(vnc_port), "-viewonly", "-nopw"],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        env=x11vnc_env
    )
    if not wait_for_port_bound(vnc_port, timeout=5.0):
        x11vnc_proc.terminate()
        raise RuntimeError(f"x11vnc failed to bind port {vnc_port}")

    # websockify
    websockify_proc = subprocess.Popen(
        ["websockify", "--web", NOVNC_PATH,
         str(web_port), f"localhost:{vnc_port}"],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
    )
    if not wait_for_port_bound(web_port, timeout=5.0):
        websockify_proc.terminate()
        raise RuntimeError(f"websockify failed to bind port {web_port}")

    ACTIVE_SLOTS[slot_id] = {
        "xvfb_proc": xvfb_proc,
        "x11vnc_proc": x11vnc_proc,
        "websockify_proc": websockify_proc,
        "web_port": web_port,
        "sumo_proc": None,   # current running SUMO process
    }
    print(f"[Slot {slot_id}] VNC stack started (web port {web_port})")
    return web_port


def kill_sumo_for_slot(slot_id: int):
    """Terminate only the SUMO process in the slot, keep VNC alive."""
    if slot_id in ACTIVE_SLOTS:
        info = ACTIVE_SLOTS[slot_id]
        if info.get("sumo_proc"):
            proc = info["sumo_proc"]
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
            info["sumo_proc"] = None


def full_cleanup_slot(slot_id: int):
    """Completely kill VNC stack and SUMO for a slot (used on shutdown)."""
    if slot_id in ACTIVE_SLOTS:
        info = ACTIVE_SLOTS[slot_id]
        # Kill SUMO if any
        if info.get("sumo_proc"):
            try:
                info["sumo_proc"].terminate()
                info["sumo_proc"].wait(timeout=2)
            except:
                pass
        # Kill VNC processes
        for key in ["websockify_proc", "x11vnc_proc", "xvfb_proc"]:
            p = info.get(key)
            if p and p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    p.kill()
        del ACTIVE_SLOTS[slot_id]
    # Also kill any stray processes and clean sockets
    display = slot_id
    subprocess.run(
        f"pkill -9 -f '^Xvfb :{display}\\b'", shell=True, stderr=subprocess.DEVNULL)
    subprocess.run(f"pkill -9 -f 'x11vnc.*-rfbport {VNC_BASE_PORT+slot_id}\\b'",
                   shell=True, stderr=subprocess.DEVNULL)
    subprocess.run(
        f"pkill -9 -f 'websockify.*{WEB_BASE_PORT+slot_id}\\b'", shell=True, stderr=subprocess.DEVNULL)
    lock_file = f"/tmp/.X{display}-lock"
    if os.path.exists(lock_file):
        os.remove(lock_file)
    socket_file = f"/tmp/.X11-unix/X{display}"
    if os.path.exists(socket_file):
        os.remove(socket_file)


def parse_tripinfo(tripinfo_path: str):
    if not os.path.exists(tripinfo_path):
        return {"error": "tripinfo.xml not found"}
    try:
        tree = ET.parse(tripinfo_path)
        root = tree.getroot()
        trips = root.findall("tripinfo")
        if not trips:
            return {"vehicle_count": 0, "status": "no_data"}
        timeLoss = [float(t.get("timeLoss", 0)) for t in trips]
        waitingTime = [float(t.get("waitingTime", 0)) for t in trips]
        co_abs, nox_abs = [], []
        for t in trips:
            em = t.find("emissions")
            if em is not None:
                co_abs.append(float(em.get("CO_abs", 0)))
                nox_abs.append(float(em.get("NOx_abs", 0)))
        n = len(trips)
        return {
            "vehicle_count": n,
            "avg_delay": sum(timeLoss)/n,
            "avg_waiting": sum(waitingTime)/n,
            "total_co_mg": sum(co_abs),
            "total_nox_mg": sum(nox_abs),
        }
    except Exception as e:
        return {"error": str(e)}


# --- LIFESPAN (replaces startup/shutdown events) ---
@asynccontextmanager
async def lifespan(app: FastAPI):
    # --- STARTUP ---
    print("Pre‑starting VNC stacks for all 6 slots...")
    for slot_id in range(1, MAX_SLOTS + 1):
        try:
            web_port = start_vnc_stack(slot_id)
            print(f"Slot {slot_id} VNC ready on port {web_port}")
        except RuntimeError as e:
            print(f"Slot {slot_id} failed to start: {e}")
    print("Startup complete. All slots are ready.")

    yield  # The application runs here

    # --- SHUTDOWN ---
    print("Shutting down: killing all VNC stacks and SUMO processes...")
    for slot_id in range(1, MAX_SLOTS + 1):
        full_cleanup_slot(slot_id)
    # Extra safety: kill any remaining Xvfb/x11vnc/websockify that might have been detached
    kill_processes_by_pattern([
        "Xvfb :[0-9]",
        "x11vnc.*-rfbport",
        "websockify.*--web",
        "sumo-gui.*--delay"
    ])
    print("Cleanup finished.")


app = FastAPI(lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/status")
async def status():
    return {
        "active_slots": list(ACTIVE_SLOTS.keys()),
        "utilization": f"{len(ACTIVE_SLOTS)}/{MAX_SLOTS}"
    }


@app.get("/slots")
async def list_slots():
    slots = []
    for sid, info in ACTIVE_SLOTS.items():
        slots.append({
            "slot_id": sid,
            "viewer_url": f"http://127.0.0.1:{info['web_port']}/vnc.html?view_only=true&autoconnect=true",
            "display": f":{sid}",
            "sumo_running": info.get("sumo_proc") is not None and info["sumo_proc"].poll() is None
        })
    return {"slots": slots}


@app.post("/simulate/{slot_id}")
async def simulate(
    slot_id: int,
    net_file: UploadFile = File(...),
    rou_file: UploadFile = File(...),
    add_file: UploadFile = File(...)
):
    if slot_id < 1 or slot_id > MAX_SLOTS:
        raise HTTPException(400, f"Slot must be 1-{MAX_SLOTS}")

    async with slot_locks[slot_id]:
        # Ensure VNC stack is running (starts only once per slot)
        try:
            web_port = start_vnc_stack(slot_id)
        except RuntimeError as e:
            raise HTTPException(500, str(e))

        # Kill any previous SUMO process in this slot
        kill_sumo_for_slot(slot_id)

        # Prepare files
        work_dir = f"/tmp/soma_{slot_id}"
        os.makedirs(work_dir, exist_ok=True)
        net_path = os.path.join(work_dir, "net.xml")
        rou_path = os.path.join(work_dir, "rou.xml")
        add_path = os.path.join(work_dir, "add.xml")
        out_path = os.path.join(work_dir, "tripinfo.xml")

        try:
            with open(net_path, "wb") as f:
                f.write(await net_file.read())
            with open(rou_path, "wb") as f:
                f.write(await rou_file.read())
            with open(add_path, "wb") as f:
                f.write(await add_file.read())
        except Exception as e:
            raise HTTPException(500, f"File save error: {e}")

        env = os.environ.copy()
        env["DISPLAY"] = f":{slot_id}"

        sumo_cmd = [
            "sumo-gui",
            "-n", net_path,
            "-r", rou_path,
            "-a", add_path,
            "--tripinfo-output", out_path,
            "--device.emissions.probability", "1.0",
            "--delay", f"{SIM_DELAY}",
            "--start",
            "--quit-on-end",
            "--no-step-log", "true",
            "--window-size", "1280,720",
            "--window-pos", "0,0"
        ]

        proc = await asyncio.create_subprocess_exec(
            *sumo_cmd,
            env=env,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL
        )

        # Store the SUMO process in the slot info
        if slot_id in ACTIVE_SLOTS:
            ACTIVE_SLOTS[slot_id]["sumo_proc"] = proc

        # Wait for SUMO to finish
        returncode = await proc.wait()

        # Clear SUMO process reference
        if slot_id in ACTIVE_SLOTS:
            ACTIVE_SLOTS[slot_id]["sumo_proc"] = None

        if returncode != 0:
            return JSONResponse(status_code=500, content={"error": f"SUMO failed with exit code {returncode}"})

        metrics = parse_tripinfo(out_path)

        viewer_url = f"http://127.0.0.1:{web_port}/vnc.html?view_only=true&autoconnect=true"
        return {
            "slot": slot_id,
            "viewer_url": viewer_url,
            "display": f":{slot_id}",
            "success": "error" not in metrics,
            "metrics": metrics
        }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8000)
