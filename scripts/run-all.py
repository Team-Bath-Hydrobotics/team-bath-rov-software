import subprocess
import sys
import time
import os
import shutil
import argparse
import shlex
import threading
from pathlib import Path, PureWindowsPath

# Repository root and log directory
ROOT = Path(__file__).resolve().parent.parent
LOGS_DIR = ROOT / "logs"
LOGS_DIR.mkdir(exist_ok=True)

# Serialize terminal output from worker threads.
print_lock = threading.Lock()
def pump(name, process, log_path):
    with open(log_path, "w", encoding="utf-8") as log:
        # Copy process output to its log file and the terminal.
        for line in process.stdout:
            log.write(line)
            log.flush()
            with print_lock:
                print(f"[{name}] {line}", end="")
    # Stop reading when the process closes its output stream.

# Commands to run
COMMANDS = {}
COMMANDS["video-processor"]     = ["uv", "run", "python", "src/video_processor.py", "--config", "processor_config.json"]
COMMANDS["telemetry-processor"] = ["uv", "run", "python", "src/telemetry_processor.py", "--config", "src/config.json"]
COMMANDS["input-processor"]     = ["uv", "run", "python", "src/input_processor.py", "--config", "src/config.json"]
COMMANDS["packet-simulator"]    = ["uv", "run", "python", "src/packet_simulator.py", "--config", "src/video_config.json"]

DOCKER_RUN_COMMAND = ["docker", "compose", "up", "-d", "--wait"]
DOCKER_SHUTDOWN_COMMAND = ["docker", "compose", "down"]

# ``Popen`` starts processes directly (rather than through a shell), so bare
# ``npm`` can fail with WinError 2 on Windows even when npm works in PowerShell.
# Depending on how Node.js was installed, Windows has ``npm.cmd`` or ``npm.exe``;
# ``shutil.which`` finds whichever is on PATH. None if npm isn't installed.
NPM = shutil.which("npm")
WEB_RUN_COMMAND = [NPM, "run", "dev"]

# The video simulator needs GStreamer, which runs in WSL on Windows. Its WSL
# virtualenv lives beside the Windows one, so the two don't overwrite each other.
WSL_VENV = ".venv-wsl"


def wsl_path(path: Path) -> str:
    """Translate a Windows path (C:\\x\\y) to its WSL mount (/mnt/c/x/y)."""
    windows_path = PureWindowsPath(path)
    drive = windows_path.drive.rstrip(":").lower()
    return "/mnt/" + drive + "/" + "/".join(windows_path.parts[1:])


def wsl_simulator_command(config_path: str) -> list:
    """Run the packet simulator inside WSL with its own virtualenv."""
    inner = " ".join(
        [
            f"UV_PROJECT_ENVIRONMENT={WSL_VENV}",
            "PYTHONUNBUFFERED=1",
            "exec uv run --python 3.11 python src/packet_simulator.py",
            "--config",
            shlex.quote(wsl_path(Path(config_path))),
        ]
    )
    # A login shell, so uv (installed to ~/.local/bin) is on PATH.
    return ["wsl.exe", "--cd", wsl_path(ROOT / "packet-simulator"), "--", "bash", "-lc", inner]


# None routes subprocess output to the terminal.
PROCESS_STDOUT = None

# Track child processes for shutdown.
processes = {}

# Threads
threads = []

# Resolve and validate directory arguments during parsing.
def dir_arg(value: str) -> Path:
    path = Path(value).expanduser().resolve()
    if not path.is_dir():
        raise argparse.ArgumentTypeError(f"{path} is not a directory")
    return path

# Setup parser options
parser = argparse.ArgumentParser(description="Start the services required to develop and run the Team Bath ROV software.")
parser.add_argument(
    "--run", "-r",
    type=str,
    help="Select a service to start, such as telemetry-processor, video-processor or input-processor. Defaults to all services.",
    default="all",
)
parser.add_argument(
    "--verbose", "-v",
    action="store_true",
    help="Display service output in the terminal and write it to log files.",
) # TODO: Allow terminal output to be enabled for selected services.
parser.add_argument(
    "--web", "-w",
    default=ROOT.parent / "team-bath-rov-secondary-ui",
    type=dir_arg,
    help="Path to the secondary UI repository. Relative paths are resolved from the current directory. Defaults to the sibling team-bath-rov-secondary-ui directory."
)

parser.add_argument(
    "--no-local-video",
    action="store_true",
    help="Use the original video configs in each service directory instead of the default local video configs for generated camera feeds.",
)
parser.add_argument(
    "--exclude", "-e",
    type=str,
    default=None,
    help="Exclude a service from the selected processes."
)
parser.add_argument(
    "--no-wsl",
    action="store_true",
    help="On Windows, run the packet simulator natively instead of in WSL. Its video needs GStreamer, so without WSL it runs telemetry only.",
)
args = parser.parse_args()

if not args.no_local_video:
    COMMANDS["video-processor"][-1] = str(ROOT / "config/local-video/processor.json")
    COMMANDS["packet-simulator"][-1] = str(ROOT / "config/local-video/simulator.json")

if os.name == "nt" and not args.no_wsl:
    simulator_config = COMMANDS["packet-simulator"][-1]
    if not Path(simulator_config).is_absolute():
        simulator_config = str(ROOT / "packet-simulator" / simulator_config)
    COMMANDS["packet-simulator"] = wsl_simulator_command(simulator_config)

if args.run != "all":
    COMMANDS = {k: v for k, v in COMMANDS.items() if k in args.run}

if args.exclude != None:
    if args.exclude not in COMMANDS:
        print(f"{args.exclude} is not a recognised service. Available services:")
        print(" 1. telemetry-processor")
        print(" 2. video-processor")
        print(" 3. packet-simulator")
        print(" 4. input-processor")
        sys.exit(1)
    else:
        COMMANDS.pop(args.exclude)


# Both services use the MQTT broker.
USES_BROKER = ("telemetry-processor", "input-processor")

if any(name in COMMANDS for name in USES_BROKER):
    with open(LOGS_DIR  / "docker.log", "w") as docker_log:
        process = subprocess.Popen( DOCKER_RUN_COMMAND, cwd = ROOT / "mqtt", stdout = subprocess.PIPE, stderr = subprocess.STDOUT, text = True)
        for line in process.stdout:
            print(line, end = "")
            docker_log.write(line)
        process.wait()
    if process.returncode != 0:
        print("Docker failed to start. See", LOGS_DIR / "docker.log")
        sys.exit(1)

# TODO: Replace the startup delay with a broker readiness check.
time.sleep(2)

env = {
    **os.environ,
    "PYTHONUNBUFFERED": "1",  # Disable output buffering in Python child processes.
    # Python child processes write UTF-8, which is how their output is read back.
    # Otherwise Windows uses the system code page, and non-English Windows error
    # messages turn into replacement characters in the logs.
    "PYTHONIOENCODING": "utf-8",
}

# Main loop
for name, command in COMMANDS.items():
    log_path= LOGS_DIR / f"{name}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)

    if args.verbose:
        # Stream process output through a dedicated logging thread.
        process = subprocess.Popen(
            command,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            cwd=ROOT/name,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )

        t = threading.Thread(target=pump, args=(name, process, log_path), daemon=True)
        t.start()
        threads.append(t)

    else:
        with open(log_path, "w", encoding="utf-8") as log:
            process = subprocess.Popen(
                command,
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
                cwd=ROOT/name,
            )
    processes[name] = process
    print(f"Started {name}, logging to {log_path}")
    

web_cwd = None 
# Starting the web app can't fail once the services are running: that would end
# this script and leave them running with nothing to stop them.
if args.web is not None and NPM is None:
    print("npm isn't on PATH, so the web app isn't started. Install Node.js, or start it yourself.")
elif args.web is not None and not Path(args.web).is_dir():
    print(f"{args.web} isn't a folder, so the web app isn't started. Use --web to give the secondary UI's folder.")
elif args.web is not None:
    with open(LOGS_DIR / "web.log", "w") as web_log:
        web_cwd = args.web
        print(web_cwd)
        process = subprocess.Popen(WEB_RUN_COMMAND, stdout=web_log, stderr=subprocess.STDOUT, cwd=web_cwd)
        processes["web"] = process
        time.sleep(1)
        print("Web server process started")
        print("Hosted at http://localhost:5173")


# Monitor child processes and handle keyboard interruption.
try:
    while True:
        for name, p in processes.items():
            if p.poll() is not None:
                print(f"{name} exited with code {p.returncode}")
        time.sleep(0.5)
except KeyboardInterrupt:
    print("CTRL-C")
    print("Shutting down...") 

    if any(name in COMMANDS for name in USES_BROKER):
        process = subprocess.run(DOCKER_SHUTDOWN_COMMAND, cwd=ROOT/"mqtt", capture_output=True, text=True)
        print("Docker Compose shutdown command completed")

    try:
        # Allow child processes time to exit.
        exit_codes = [p.wait(timeout=3) for p in processes.values()]
    except subprocess.TimeoutExpired:
        # Terminate child processes that exceed the shutdown timeout.
        exit_codes = [p.terminate() for p in processes.values()]

for t in threads:
    t.join(timeout=2)

print("All processes finished")
