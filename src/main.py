import os
import signal
import asyncio 
import multiprocessing
import xml.etree.ElementTree as ET
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, UploadFile, File
from typing import Dict

# --- CONFIG ---
MAX_SLOTS = 12
ACTIVE_PROCESSES: Dict[int, int] = {}

def parse_tripinfo(tripinfo_path: str):
    """Parses detailed individual vehicle trip info from SUMO."""
    try:
        if not os.path.exists(tripinfo_path):
            return {"error": "Simulation failed to produce tripinfo.xml"}

        tree = ET.parse(tripinfo_path)
        root = tree.getroot()

        timeLoss_list = []
        waitingTime_list = []
        waitingCount_list = []
        duration_list = []
        vehicle_count = 0

        for trip in root.findall("tripinfo"):
            timeLoss_list.append(float(trip.get("timeLoss", 0)))
            waitingTime_list.append(float(trip.get("waitingTime", 0)))
            waitingCount_list.append(float(trip.get("waitingCount", 0)))
            duration_list.append(float(trip.get("duration", 0)))
            vehicle_count += 1

        if vehicle_count == 0:
            return {"vehicle_count": 0, "avg_delay": 0, "avg_waiting": 0, "avg_stops": 0, "avg_duration": 0}

        total_delay = sum(timeLoss_list)
        total_waiting = sum(waitingTime_list)
        total_stops = sum(waitingCount_list)

        return {
            "vehicle_count": vehicle_count,
            "avg_delay": total_delay / vehicle_count,
            "total_delay": total_delay,
            "avg_waiting": total_waiting / vehicle_count,
            "total_waiting": total_waiting,
            "avg_stops": total_stops / vehicle_count,
            "total_stops": total_stops,
            "avg_duration": sum(duration_list) / vehicle_count
        }
    except Exception as e:
        return {"error": f"Parsing Error: {str(e)}"}

def cleanup_slot(slot_id: int):
    """Terminates the sumo process in a specific slot."""
    if slot_id in ACTIVE_PROCESSES:
        pid = ACTIVE_PROCESSES[slot_id]
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        finally:
            del ACTIVE_PROCESSES[slot_id]

@asynccontextmanager
async def lifespan(app: FastAPI):
    print("S.O.M.A. Engine: Non-Blocking Mode Active.")
    yield
    for slot in list(ACTIVE_PROCESSES.keys()):
        cleanup_slot(slot)

app = FastAPI(lifespan=lifespan)

@app.get("/status")
async def get_status():
    return {
        "status": "online",
        "active_slots": list(ACTIVE_PROCESSES.keys()),
        "utilization": f"{len(ACTIVE_PROCESSES)}/{MAX_SLOTS}"
    }

@app.post("/simulate/{slot_id}")
async def run_simulation(
    slot_id: int, 
    net_file: UploadFile = File(...), 
    rou_file: UploadFile = File(...), 
    add_file: UploadFile = File(...)
):
    if slot_id < 1 or slot_id > MAX_SLOTS:
        raise HTTPException(status_code=400, detail="Slot ID must be between 1-9")
    
    cleanup_slot(slot_id)
    
    work_dir = f"/tmp/soma_slot_{slot_id}"
    os.makedirs(work_dir, exist_ok=True)
    
    paths = {
        "net": os.path.join(work_dir, "net.xml"),
        "rou": os.path.join(work_dir, "rou.xml"),
        "add": os.path.join(work_dir, "add.xml"),
        "out": os.path.join(work_dir, "tripinfo.xml")
    }

    try:
        for key, path in [("net", paths["net"]), ("rou", paths["rou"]), ("add", paths["add"])]:
            content = await locals()[f"{key}_file"].read()
            with open(path, "wb") as f: f.write(content)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"File write error: {e}")

    sumo_cmd = [
        "sumo", "-n", paths["net"], "-r", paths["rou"], "-a", paths["add"],
        "--tripinfo-output", paths["out"], "--no-step-log", "true", "--no-warnings", "true"
    ]

    try:
        process = await asyncio.create_subprocess_exec(
            *sumo_cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )
        ACTIVE_PROCESSES[slot_id] = process.pid

        await process.wait() 
        
    except Exception as e:
        cleanup_slot(slot_id)
        return {"slot": slot_id, "success": False, "error": str(e)}

    results = parse_tripinfo(paths["out"])
    
    if slot_id in ACTIVE_PROCESSES:
        del ACTIVE_PROCESSES[slot_id]
    
    return {"slot": slot_id, "success": "error" not in results, "metrics": results}

if __name__ == "__main__":
    multiprocessing.freeze_support()
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000, workers=1)