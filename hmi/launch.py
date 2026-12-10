#!/usr/bin/env python3
"""Run this checkout or its local deb using relative YAML references."""
from __future__ import annotations

import argparse
import codecs
import fcntl
import json
import math
import queue
import threading
import os
import secrets
from pathlib import Path
import shutil
import signal
import socket
import struct
import subprocess
import sys
import time
from urllib.request import ProxyHandler, Request, build_opener
from urllib.parse import urlsplit

PROGRAM_ROOT = Path(__file__).resolve().parent
SOURCE_ROOT = PROGRAM_ROOT / "hmi" if (PROGRAM_ROOT / "hmi").is_dir() else PROGRAM_ROOT
DEFAULT_PLATFORM_URL = "https://10.43.17.214:8443"
MAX_DESKTOP_WINDOWS = 2
# Only the local child gateway uses this opener. Never send readiness requests
# or the private shutdown token to a workstation proxy.
open_gateway = build_opener(ProxyHandler({})).open
# The launcher itself needs YAML before gateway_environment() can set PYTHONPATH.
# A clean 22.04 machine has no Python 3.12 site packages outside this bundle.
if (PROGRAM_ROOT / "runtime").is_dir():
    sys.path.insert(0, str(PROGRAM_ROOT / "runtime"))

class RotatingProcessFile:
    """Writer-owned unbuffered FD: no logging atexit or Python buffer flush.

    A disk syscall can still block the daemon writer. No other thread closes
    or flushes this FD; process termination releases it at the OS boundary.
    """
    def __init__(self, path, *, max_bytes, backups):
        self.path = Path(path)
        self.max_bytes, self.backups = max_bytes, backups
        self.fd = None
        self._open()

    def _open(self):
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            size = os.fstat(fd).st_size
        except BaseException:
            os.close(fd)
            raise
        self.fd, self.size = fd, size

    def write(self, text):
        data = text.encode("utf-8", errors="replace")
        if self.size + len(data) > self.max_bytes:
            self.rotate()
        view = memoryview(data)
        while view:
            written = os.write(self.fd, view)
            if written <= 0:
                raise OSError("log write made no progress")
            self.size += written
            view = view[written:]

    def rotate(self):
        self.close()
        for number in range(self.backups - 1, 0, -1):
            source = self.path.with_name(self.path.name + f".{number}")
            if source.exists():
                source.replace(self.path.with_name(self.path.name + f".{number + 1}"))
        if self.path.exists():
            self.path.replace(self.path.with_name(self.path.name + ".1"))
        self._open()

    def close(self):
        if self.fd is not None:
            fd, self.fd = self.fd, None
            os.close(fd)


class BoundedProcessLog:
    """Drain child output independently of disk; retain bounded recent diagnostics.

    Existing legacy logs are preserved once before starting managed rotation.
    Under a slow/full disk, diagnostic bytes may be dropped, never silently:
    counters are persisted separately and a recovery marker enters the log.
    """
    def __init__(self, path, *, max_bytes=8 * 1024 * 1024, backups=4, capacity=256):
        self.path = Path(path)
        self.max_bytes = max_bytes
        self.backups = backups
        self.queue = queue.Queue(maxsize=capacity)
        self.dropped_bytes = 0
        self.failed_bytes = 0
        self.last_error = ""
        self.close_timed_out = False
        self._done = threading.Event()
        self._reader = None
        self._writer = None
        self._lock = threading.Lock()

    def attach(self, stream):
        self._writer = threading.Thread(target=self._write_loop, daemon=True, name="hmi-log-writer")
        self._reader = threading.Thread(target=self._read_loop, args=(stream,), daemon=True, name="hmi-log-drain")
        self._writer.start()
        self._reader.start()

    def _read_loop(self, stream):
        try:
            while True:
                chunk = os.read(stream.fileno(), 4096)
                if not chunk:
                    break
                try:
                    self.queue.put_nowait(chunk)
                except queue.Full:
                    with self._lock:
                        self.dropped_bytes += len(chunk)
        except OSError as exc:
            self.last_error = str(exc)
        finally:
            stream.close()
            self._done.set()

    def snapshot(self):
        with self._lock:
            return dict(dropped_bytes=self.dropped_bytes, failed_bytes=self.failed_bytes,
                        last_error=self.last_error, pending_chunks=self.queue.unfinished_tasks,
                        close_timed_out=self.close_timed_out)

    def _save_status(self):
        path = self.path.with_suffix(self.path.suffix + ".status.json")
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.snapshot()), encoding="utf-8")
        tmp.replace(path)

    def _write_loop(self):
        handler = None
        reported = (0, 0)
        next_status = 0.0
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        try:
            while not self._done.is_set() or not self.queue.empty():
                try:
                    chunk = self.queue.get(timeout=.1)
                except queue.Empty:
                    chunk = None
                try:
                    if handler is None:
                        # Preserve pre-existing evidence once. Retry sink setup
                        # after disk recovery while the reader keeps draining.
                        managed = self.path.with_suffix(self.path.suffix + ".managed")
                        if not managed.exists():
                            if self.path.exists():
                                self.path.rename(self.path.with_name(self.path.name + ".legacy-" + str(time.time_ns())))
                            managed.touch()
                        handler = RotatingProcessFile(
                            self.path, max_bytes=self.max_bytes, backups=self.backups)
                    counters = (self.dropped_bytes, self.failed_bytes)
                    text = "" if chunk is None else decoder.decode(chunk)
                    if counters != reported:
                        text = (f"\n[HMI LOG DEGRADED: dropped_bytes={counters[0]} failed_bytes={counters[1]}]\n" + text)
                    if text:
                        handler.write(text)
                        reported = counters
                    if time.monotonic() >= next_status:
                        self._save_status()
                        next_status = time.monotonic() + 1.0
                except OSError as exc:
                    with self._lock:
                        self.failed_bytes += len(chunk or b"")
                        self.last_error = str(exc)
                    if handler is not None:
                        try:
                            handler.close()
                        except OSError:
                            pass
                        handler = None
                    # A partial write is uncertain: count it, never retry the
                    # same chunk. Later chunks may resume after disk recovery.
                    time.sleep(.05)
                finally:
                    if chunk is not None:
                        self.queue.task_done()
            # Preserve a truncated final UTF-8 code point as an explicit
            # replacement instead of silently swallowing buffered bytes.
            tail_bytes = len(decoder.getstate()[0])
            tail = decoder.decode(b"", final=True)
            if tail and handler is not None:
                try:
                    handler.write(tail)
                except OSError as exc:
                    self.failed_bytes += tail_bytes
                    self.last_error = str(exc)
        finally:
            if handler is not None:
                try:
                    handler.close()
                except OSError as exc:
                    self.last_error = str(exc)
            try:
                self._save_status()
            except OSError:
                pass

    def close(self, timeout=2.0):
        # Called only after supervised shutdown. Never signal/kill a child here.
        # Only the writer owns disk/status I/O; even a wedged disk must not
        # extend this join deadline or race the writer's status replacement.
        deadline = time.monotonic() + timeout
        for thread in (self._reader, self._writer):
            if thread is not None:
                thread.join(max(0., deadline - time.monotonic()))
        self.close_timed_out = any(t is not None and t.is_alive()
                                   for t in (self._reader, self._writer))
        return self.snapshot()


stopping = False
update_stopping = False
stop_generation = 0


def process_start(pid: int) -> str:
    value = Path(f"/proc/{pid}/stat").read_text()
    return value[value.rfind(")") + 2:].split()[19]


def running(state: Path) -> dict:
    try:
        data = json.loads(state.read_text())
        if data["start"] != process_start(int(data["pid"])):
            return {}
        args = Path(f'/proc/{data["pid"]}/cmdline').read_bytes().split(b"\0")
        if str(Path(__file__).resolve()).encode() not in args:
            return {}
        return data
    except (OSError, ValueError, KeyError, json.JSONDecodeError):
        return {}


def request_stop(_signum=None, _frame=None):
    global stopping, stop_generation
    stopping = True
    stop_generation += 1


def request_update_stop(_signum=None, _frame=None):
    global update_stopping
    update_stopping = True
    request_stop()


def site_stop_address(root: Path, pid: int) -> Path:
    return root / f"run/site-stop-{pid}.sock"


def site_stop_message(pid: int, start: str) -> bytes:
    return f"stop-site-isolated {pid} {start}".encode("ascii")


def socket_peer(connection: socket.socket) -> tuple[int, int]:
    credentials = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII"))
    pid, uid, _gid = struct.unpack("iII", credentials)
    return pid, uid


class SiteIsolationControl:
    """Receive a same-user, one-attempt confirmation on the launcher thread."""

    def __init__(self, root: Path, pid: int, start: str):
        self.address = site_stop_address(root, pid)
        self.message = site_stop_message(pid, start)
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        bound = False
        try:
            self.listener.bind(str(self.address))
            bound = True
            self.address.chmod(0o600)
            self.listener.listen(1)
            self.listener.setblocking(False)
        except OSError:
            self.listener.close()
            if bound:
                self.address.unlink(missing_ok=True)
            raise

    def receive(self) -> bool:
        try:
            connection, _address = self.listener.accept()
            with connection:
                connection.settimeout(.1)
                _pid, uid = socket_peer(connection)
                if uid != os.geteuid() or connection.recv(128) != self.message:
                    return False
                connection.sendall(b"accepted")
                return True
        except OSError:
            return False

    def close(self) -> None:
        self.listener.close()
        self.address.unlink(missing_ok=True)


def request_site_isolated_stop(root: Path, data: dict) -> None:
    if data.get("site_isolated_stop") is not True:
        raise RuntimeError("当前运行的启动器没有现场隔离退出端点，未发送退出请求。")
    pid, start = int(data["pid"]), data["start"]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as client:
            client.settimeout(2.0)
            client.connect(str(site_stop_address(root, pid)))
            peer_pid, peer_uid = socket_peer(client)
            if (peer_pid != pid or peer_uid != os.geteuid() or process_start(peer_pid) != start):
                raise RuntimeError("无法验证现场隔离退出端点的启动器身份，未发送退出请求。")
            client.sendall(site_stop_message(pid, start))
            if client.recv(128) != b"accepted":
                raise RuntimeError("运行实例未确认现场隔离退出请求，请检查 status 和日志。")
    except OSError as exc:
        raise RuntimeError(f"现场隔离退出端点通信失败，请检查 status 和日志。{exc}") from exc


def raise_existing(root: Path, data: dict) -> bool:
    """Only send a window request to this verified launcher's private sockets."""
    pid = data.get("pid")
    if not isinstance(pid, int) or pid <= 0:
        return False
    expected = {str(desktop_address(root, pid, slot))
                for slot in range(1, MAX_DESKTOP_WINDOWS + 1)}
    addresses = data.get("activation_sockets")
    if not isinstance(addresses, list):
        addresses = [data.get("activation_socket")]
    for address in addresses:
        if not isinstance(address, str) or address not in expected:
            continue
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(1.0)
                client.connect(address)
                client.sendall(b"raise\n")
            return True
        except OSError:
            continue
    return False


def desktop_address(root: Path, pid: int, slot: int) -> Path:
    suffix = "" if slot == 1 else f"-{slot}"
    return root / f"run/desktop-{pid}{suffix}.sock"


class DesktopChildren:
    """Launch and reap isolated Qt processes under the existing gateway owner."""

    def __init__(self, root: Path, url: str, env: dict[str, str]) -> None:
        self.root = root
        self.url = url
        self.env = env
        self.processes: dict[int, subprocess.Popen] = {}
        self.logs: dict[int, BoundedProcessLog] = {}
        self.read_fd, self.write_fd = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)

    def spawn(self) -> bool:
        for slot in range(1, MAX_DESKTOP_WINDOWS + 1):
            if slot in self.processes:
                continue
            previous_log = self.logs.get(slot)
            if previous_log and previous_log.close(timeout=0)["close_timed_out"]:
                continue
            path = self.root / "logs" / ("desktop.log" if slot == 1 else f"desktop-{slot}.log")
            sink = BoundedProcessLog(path)
            address = desktop_address(self.root, os.getpid(), slot)
            process = subprocess.Popen(
                [sys.executable, "-m", "factory_hmi.desktop", "--gateway-url", self.url],
                cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                env=dict(self.env, RP1_HMI_ACTIVATION_SOCKET=str(address),
                         RP1_HMI_STATION_CONFIG_DIR=str(self.root / "config/stations"),
                         RP1_HMI_LAUNCHER_PATH=str(Path(__file__).resolve()),
                         RP1_HMI_NEW_WINDOW_FD=str(self.write_fd)),
                pass_fds=(self.write_fd,),
            )
            self.processes[slot] = process
            self.logs[slot] = sink
            sink.attach(process.stdout)
            return True
        return False

    def reap(self) -> tuple[bool, bool]:
        exited = failed = False
        for slot, process in list(self.processes.items()):
            if (code := process.poll()) is not None:
                exited = True
                if code:
                    failed = True
                    print(f"Desktop {slot} exited with status {code}; see desktop logs.",
                          file=sys.stderr, flush=True)
                del self.processes[slot]
                try:
                    desktop_address(self.root, os.getpid(), slot).unlink(missing_ok=True)
                except OSError as exc:
                    print(f"Could not remove desktop {slot} activation socket: {exc}", file=sys.stderr, flush=True)
        return exited, failed

    def spawn_requested(self) -> bool:
        try:
            requested = b"+" in os.read(self.read_fd, 64)
        except BlockingIOError:
            return False
        if not requested:
            return False
        try:
            return self.spawn()
        except (OSError, RuntimeError) as exc:
            print(f"Could not open another desktop: {exc}", file=sys.stderr, flush=True)
            return False

    def snapshot(self) -> dict:
        slots = sorted(self.processes)
        addresses = [str(desktop_address(self.root, os.getpid(), slot))
                     for slot in slots]
        return {"activation_socket": addresses[0] if addresses else None,
                "activation_sockets": addresses,
                "desktop_pids": [self.processes[slot].pid for slot in slots]}

    def stop_requests(self) -> None:
        os.close(self.read_fd)
        os.close(self.write_fd)

    def close_logs(self) -> None:
        for sink in self.logs.values():
            sink.close()


def seed_configs(root: Path, *, offline: bool, offline_access: str) -> None:
    import yaml
    for directory in ("run", "logs", "data", "config/stations", "data/trajectories"):
        (root / directory).mkdir(parents=True, exist_ok=True, mode=0o700)
    seeds = {
        "config/plc_cabinet.yaml": SOURCE_ROOT / "factory_hmi/config/plc_cabinet.yaml",
        "config/reliability_platform.yaml": SOURCE_ROOT / "factory_hmi/config/reliability_platform.yaml",
        "config/can-policy.yaml": SOURCE_ROOT / "packaging/local-can-policy.yaml",
        "config/can-disabled": SOURCE_ROOT / "packaging/can-disabled",
        "config/platform-ca.crt": SOURCE_ROOT / "packaging/platform-ca.crt",
    }
    seeds.update({"config/stations/" + p.name: p for p in (SOURCE_ROOT / "scripts/config").glob("*.yaml")})
    for relative, source in seeds.items():
        destination = root / relative
        if not destination.exists() and source.is_file():
            shutil.copy2(source, destination)
    (root / "config/can-disabled").chmod(0o700)
    # Motor public resources originate in the installed, source-pinned bundle.
    # This provisions files only; it never opens CAN, enables motors or flashes.
    import runpy
    try:
        helper = runpy.run_path(str(SOURCE_ROOT / "factory_hmi/bundled_motor_assets.py"))
        result = helper["seed_motor_assets"](root, SOURCE_ROOT / "factory_hmi/resources/motor-maintenance")
        if result["status"] != "ready":
            print("电机离线资源：保留已有专用信任配置，未覆盖。", file=sys.stderr, flush=True)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print("电机离线资源初始化未完成：" + str(exc), file=sys.stderr, flush=True)
    if offline:
        # Always replace the private test profile from this checkout. Never use
        # a persisted real-PLC profile, even if someone edited the test state.
        config = yaml.safe_load(seeds["config/plc_cabinet.yaml"].read_text())
        config.update(driver="mock", access_mode=offline_access)
        (root / "config/plc_cabinet.yaml").write_text(yaml.safe_dump(config, sort_keys=False))


def gateway_environment(root: Path, runtime: Path | None, *, offline: bool, driver: str, mode: str) -> dict:
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("RP1_FACTORY_", "RP1_RELIABILITY_"))}
    env.pop("PYTHONPATH", None)
    for setting in (
        "RP1_FACTORY_LEASE_TIMEOUT_S",
        "RP1_FACTORY_RECORD_RESERVE_BYTES",
        "RP1_FACTORY_TRAJECTORY_MAX_BYTES",
        "RP1_FACTORY_TRAJECTORY_UPLOAD_TIMEOUT_S",
    ):
        if setting in os.environ:
            env[setting] = os.environ[setting]
    env.update({
        "RP1_FACTORY_DATA_ROOT": "data",
        "RP1_FACTORY_ALLOWED_CONFIG_ROOT": "config/stations",
        "RP1_FACTORY_ALLOWED_TRAJECTORY_ROOT": "data/trajectories",
        "RP1_FACTORY_PLC_CONFIG": "config/plc_cabinet.yaml",
        "RP1_FACTORY_CAN_POLICY": "config/can-policy.yaml" if offline else "/etc/rp1-test-hmi/can-policy.yaml",
        "RP1_FACTORY_CAN_HELPER_PATH": str(root / "config/can-disabled") if offline else "/usr/lib/rp1-test-hmi/factory-hmi-can-helper",
        "RP1_FACTORY_CAN_DISABLED": "1" if offline else "0",
        "RP1_FACTORY_PLATFORM_URL": "" if offline else DEFAULT_PLATFORM_URL,
        "RP1_FACTORY_PLATFORM_MODE": "reliability_v1",
        "RP1_FACTORY_STATION_ID": f"RP1-{socket.gethostname()}",
        "RP1_FACTORY_STATION_NAME": f"本机 · {'PLC 模拟' if driver == 'mock' else 'PLC 实机'} · {mode} · {socket.gethostname()}",
        "RP1_FACTORY_BENCH_ID": "",
        "RP1_RELIABILITY_PROFILES": "config/reliability_platform.yaml",
        "PYTHONPATH": str(SOURCE_ROOT),
        "RP1_HMI_STATE_ROOT": str(root),
        "RP1_HMI_LOCAL_MAINTENANCE_TOKEN": secrets.token_urlsafe(32),
    })
    # Keep the workstation's selected platform across software upgrades. The
    # The package default is the site platform. Other sites may set an
    # explicit URL without rebuilding or replacing any saved user settings.
    if not offline:
        platform_file = root / "config/platform-url.txt"
        platform_url = os.environ.get("RP1_FACTORY_PLATFORM_URL", "").strip()
        if not platform_url and platform_file.is_file():
            platform_url = platform_file.read_text(encoding="utf-8").strip()
        if platform_url:
            parsed = urlsplit(platform_url)
            if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                    or parsed.password is not None or parsed.query or parsed.fragment):
                raise ValueError("平台地址须为不含凭据或查询参数的 HTTPS 地址。")
            env["RP1_FACTORY_PLATFORM_URL"] = platform_url.rstrip("/")
        if env["RP1_FACTORY_PLATFORM_URL"] == DEFAULT_PLATFORM_URL:
            env["RP1_FACTORY_PLATFORM_DIRECT"] = "1"
    ca = root / "config/platform-ca.crt"
    if ca.is_file():
        env["SSL_CERT_FILE"] = str(ca)
    # The first trusted key is provisioned by an administrator separately. Do
    # not seed it from a download or silently trust a key next to a release.
    update_key = root / "config/update-public-key.pem"
    if update_key.is_file():
        env.setdefault("RP1_HMI_UPDATE_PUBLIC_KEY", str(update_key))
    motor_key = root / "config/motor-firmware-public-key.pem"
    if motor_key.is_file():
        env.setdefault("RP1_MOTOR_FIRMWARE_PUBLIC_KEY", str(motor_key))
    motor_policy = root / "config/motor-ota-policy.json"
    if motor_policy.is_file() and not motor_policy.is_symlink():
        env.setdefault("RP1_MOTOR_OTA_POLICY", str(motor_policy))
    if runtime is not None:
        env["PYTHONPATH"] += os.pathsep + str(runtime)
        library_paths = [runtime]
        qt_libraries = runtime / "PySide6/Qt/lib"
        if qt_libraries.is_dir():
            library_paths.append(qt_libraries)
        env["LD_LIBRARY_PATH"] = os.pathsep.join(str(path) for path in library_paths)
        env["QT_QPA_PLATFORM_PLUGIN_PATH"] = str(runtime / "PySide6/Qt/plugins")
    return env


def wait_health(process: subprocess.Popen, url: str, driver: str, mode: str) -> None:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and process.poll() is None and not stopping:
        try:
            with open_gateway(url + "/api/v1/health", timeout=1) as response:
                health = json.load(response)
            with open_gateway(url + "/api/v1/plc/snapshot?include_history=false", timeout=1) as response:
                plc = json.load(response)
            if health.get("ok") and plc.get("driver") == driver and plc.get("access_mode") == mode:
                return
        except OSError:
            pass
        time.sleep(0.2)
    raise RuntimeError("网关启动失败，请检查用户状态目录 logs/gateway.log")


def write_state(state: Path, data: dict) -> None:
    temporary = state.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False))
    temporary.replace(state)


def prepare_gateway(process: subprocess.Popen, url: str, token: str, site_isolated: bool = False) -> dict:
    """Do not send a process signal until the live gateway acknowledges close."""
    method = "POST"
    while process.poll() is None:
        headers = {"X-RP1-Shutdown-Token": token}
        if site_isolated and method == "POST":
            headers["X-RP1-Site-Isolated"] = "1"
        request = Request(url + "/api/v1/lifecycle/shutdown", method=method,
                          headers=headers)
        try:
            with open_gateway(request, timeout=2) as response:
                result = json.load(response)
        except (OSError, ValueError) as exc:
            return {"state": "blocked", "ready": False,
                    "detail": f"Shutdown handshake unavailable: {exc}"}
        if not isinstance(result, dict):
            return {"state": "blocked", "ready": False, "detail": "Invalid shutdown handshake response"}
        if site_isolated and result.get("site_isolated") is not True:
            return {"state": "blocked", "ready": False,
                    "detail": "Gateway did not acknowledge the site-isolated shutdown attempt"}
        if result.get("state") in {"ready", "blocked"}:
            return result
        method = "GET"
        time.sleep(.2)
    return {"state": "exited", "ready": False, "detail": "Gateway already exited"}


def finish(process: subprocess.Popen | None, *, allow_kill: bool = False) -> bool:
    # Kept as a compatible keyword for callers, but no shutdown path may
    # escalate to SIGKILL. A deadline is not evidence of safe resource release.
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            return False
    return True


def record_shutdown(state: Path, result: dict) -> None:
    try:
        data = json.loads(state.read_text())
        data["shutdown"] = result
        write_state(state, data)
    except (OSError, ValueError) as exc:
        print(f"Cannot persist shutdown status: {exc}", file=sys.stderr, flush=True)


def supervised_shutdown(gateway, desktop, url: str, token: str, state: Path, *, extra_desktops=(),
                        isolation_control: SiteIsolationControl | None = None,
                        site_isolated: bool = False) -> None:
    while gateway is not None and gateway.poll() is None:
        generation = stop_generation
        record_shutdown(state, {"state": "preparing", "ready": False})
        result = prepare_gateway(gateway, url, token, site_isolated)
        site_isolated = False
        record_shutdown(state, result)
        if result.get("ready") is True and result.get("state") == "ready":
            break
        if gateway.poll() is not None:
            break
        print("退出未完成，保留网关与单实例锁：" + str(result.get("detail", "unknown"))
              + "。排除原因后重新发起退出请求。", file=sys.stderr, flush=True)
        # A retry requires a new signal or a fresh site-isolation confirmation.
        while gateway.poll() is None and stop_generation == generation:
            if isolation_control is not None and isolation_control.receive():
                site_isolated = True
                break
            time.sleep(.2)
    desktops = (desktop, *extra_desktops) if desktop is not None else extra_desktops
    for process in desktops:
        finish(process)
    finish(gateway)
    # Keep the real launcher identity and inode lock until every owned child
    # exits. Neither an updater timeout nor a second signal authorizes a kill.
    while any(process is not None and process.poll() is None for process in (*desktops, gateway)):
        time.sleep(.2)


def main() -> int:
    # Dispatch before loading desktop/gateway dependencies or taking their lock.
    # check/stage are also usable from a terminal on a machine without Qt.
    if len(sys.argv) > 1 and sys.argv[1] in {"update", "check-update"}:
        import runpy
        update_main = runpy.run_path(str(SOURCE_ROOT / "factory_hmi/updates.py"))["main"]
        arguments = sys.argv[2:]
        if sys.argv[1] == "check-update":
            arguments = ["check", *arguments]
        elif not arguments or arguments[0].startswith("-"):
            arguments = ["check", *arguments]
        return update_main(arguments)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", nargs="?", choices=("start", "stop", "status"), default="start")
    parser.add_argument("--runtime-dir", type=Path, help="Optional offline Python 3.12 release runtime")
    parser.add_argument("--state-dir", type=Path, help="Writable state root; defaults to XDG_STATE_HOME/rp1-test-hmi")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--lease-timeout", type=float,
                        default=os.environ.get("RP1_FACTORY_LEASE_TIMEOUT_S", "30"))
    parser.add_argument("--gateway-only", action="store_true")
    parser.add_argument("--update-monitor", action="store_true", help="Post-update monitor only; disables CAN/control without changing saved config")
    parser.add_argument("--duration", type=float, default=0)
    parser.add_argument("--offline-check", action="store_true", help="Dedicated mock PLC; no hardware or platform connection")
    parser.add_argument("--offline-access", choices=("control", "monitor"), default="control")
    parser.add_argument("--site-isolated", action="store_true",
                        help="仅用于 stop。确认共享柜和全部受影响工位已现场隔离，"
                             "测试已停止、电机已失能、机械负载已安全支撑，"
                             "柜内、外部及独立供电均已切断，再退出 HMI。")
    parser.add_argument("--expected-launcher", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.site_isolated and args.action != "stop":
        parser.error("--site-isolated 仅用于 stop")
    if args.expected_launcher and not args.site_isolated:
        parser.error("--expected-launcher 仅用于现场隔离退出")
    if not math.isfinite(args.lease_timeout) or not 0 < args.lease_timeout <= 300:
        parser.error("--lease-timeout must be finite and in (0, 300] seconds")
    if not 1024 <= args.port <= 65535:
        raise RuntimeError("gateway port must be in [1024, 65535]")
    state_home = Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state"))).expanduser()
    if not state_home.is_absolute():
        raise RuntimeError("XDG_STATE_HOME must be absolute")
    # Offline mode has a separate child even when --state-dir is explicit.
    root = (args.state_dir or state_home / "rp1-test-hmi").expanduser().resolve()
    if args.offline_check:
        root /= "offline-check"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    (root / "run").mkdir(exist_ok=True, mode=0o700)
    state = root / "run/launcher.json"
    data = running(state)
    if args.action == "status":
        print(json.dumps({"running": bool(data), "state_root": str(root), **data}, ensure_ascii=False))
        return 0
    if args.action == "stop":
        if data:
            if args.site_isolated:
                if args.expected_launcher and args.expected_launcher != f'{data["pid"]}:{data["start"]}':
                    raise RuntimeError("上位机实例已变化，请在当前窗口重新确认现场隔离。")
                request_site_isolated_stop(root, data)
            else:
                os.kill(int(data["pid"]), signal.SIGTERM)
            for _ in range(75):
                if not running(state):
                    print("HMI and its own gateway stopped.")
                    return 0
                time.sleep(0.2)
            if args.site_isolated:
                raise RuntimeError("现场隔离退出尚未完成。请检查 status 和日志，解决阻塞后重新发起退出请求。")
            raise RuntimeError("Stop is incomplete; gateway and launcher remain alive. Check status/logs, resolve the blocker, then run stop again.")
        print("HMI is already stopped.")
        return 0
    runtime = args.runtime_dir
    if runtime is None:
        for candidate in (PROGRAM_ROOT / "runtime", SOURCE_ROOT / ".local-runtime"):
            if candidate.is_dir():
                runtime = candidate
                break
    if runtime is not None:
        runtime = runtime.expanduser().resolve(strict=True)
        if sys.version_info[:2] != (3, 12):
            raise RuntimeError("Bundled release runtime requires Python 3.12")
    os.umask(0o077)
    with (root / "run/launcher.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("HMI 窗口恢复请求已发送。" if raise_existing(root, running(state))
                  else "HMI 已在运行，窗口尚未就绪或该旧实例不支持窗口恢复。")
            return 0
        seed_configs(root, offline=args.offline_check, offline_access=args.offline_access)
        import yaml
        config = yaml.safe_load((root / "config/plc_cabinet.yaml").read_text())
        driver, mode = config.get("driver"), config.get("access_mode")
        if driver not in {"mock", "modbus_tcp"} or mode not in {"monitor", "control"}:
            raise RuntimeError("Explicit PLC driver and access_mode are required")
        if args.offline_check and driver != "mock":
            raise RuntimeError("Offline validation must use mock PLC")
        with socket.socket() as check:
            check.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            check.bind(("127.0.0.1", args.port))
        env = gateway_environment(root, runtime, offline=args.offline_check, driver=driver, mode=mode)
        if args.update_monitor:
            monitor_config = dict(config, access_mode="monitor")
            monitor_path = root / "run/update-monitor-plc.yaml"
            monitor_path.write_text(yaml.safe_dump(monitor_config, sort_keys=False))
            mode = "monitor"
            env.update({"RP1_FACTORY_PLC_CONFIG": str(monitor_path), "RP1_FACTORY_CAN_DISABLED": "1",
                        "RP1_FACTORY_CAN_HELPER_PATH": str(root / "config/can-disabled"),
                        "RP1_HMI_UPDATE_MONITOR_ONLY": "1"})
        signal.signal(signal.SIGTERM, request_stop)
        signal.signal(signal.SIGINT, request_stop)
        signal.signal(signal.SIGUSR1, request_update_stop)
        gateway = None
        shutdown_token = secrets.token_urlsafe(32)
        url = f"http://127.0.0.1:{args.port}"
        glog = BoundedProcessLog(root / "logs/gateway.log")
        desktops = None if args.gateway_only else DesktopChildren(root, url, env)
        pid = os.getpid()
        start = process_start(pid)
        isolation_control = None
        site_isolated = False
        try:
            try:
                isolation_control = SiteIsolationControl(root, pid, start)
            except OSError as exc:
                print(f"无法打开现场隔离退出端点：{exc}", file=sys.stderr, flush=True)
            try:
                gateway = subprocess.Popen(
                    [sys.executable, "-m", "factory_hmi.gateway", "--host", "127.0.0.1", "--port", str(args.port),
                     "--data-root", "data", "--lease-timeout", str(args.lease_timeout)],
                    cwd=root, env=dict(env, RP1_FACTORY_SHUTDOWN_TOKEN=shutdown_token),
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                )
                glog.attach(gateway.stdout)
                launch_state = {"pid": pid, "start": start,
                                "gateway_pid": gateway.pid, "gateway": url, "driver": driver,
                                "access_mode": mode, "read_only": mode == "monitor",
                                "update_safe_exit": True, "shutdown_handshake": True,
                                "site_isolated_stop": isolation_control is not None}
                write_state(state, launch_state)
                wait_health(gateway, url, driver, mode)
                if desktops is not None:
                    desktops.spawn()
                    write_state(state, {**launch_state, **desktops.snapshot()})
                print(f"HMI ready: PLC {driver}, {mode}, {url}", flush=True)
                deadline = time.monotonic() + args.duration if args.duration > 0 else None
                while not stopping:
                    if isolation_control is not None and isolation_control.receive():
                        site_isolated = True
                        break
                    if gateway.poll() is not None:
                        raise RuntimeError("Gateway exited unexpectedly; see logs.")
                    if desktops is not None:
                        exited, failed = desktops.reap()
                        spawned = not stopping and desktops.spawn_requested()
                        if exited or spawned:
                            try:
                                write_state(state, {**launch_state, **desktops.snapshot()})
                            except OSError as exc:
                                print(f"Could not update desktop process status: {exc}", file=sys.stderr, flush=True)
                        if not desktops.processes:
                            if failed:
                                raise RuntimeError("Last desktop exited unexpectedly; see logs.")
                            break
                    if deadline is not None and time.monotonic() >= deadline:
                        break
                    time.sleep(0.2)
            finally:
                if desktops is not None:
                    desktops.stop_requests()
                supervised_shutdown(gateway, None, url, shutdown_token, state,
                                    extra_desktops=tuple(desktops.processes.values()) if desktops else (),
                                    isolation_control=isolation_control, site_isolated=site_isolated)
                if desktops is not None:
                    desktops.reap()
                state.unlink(missing_ok=True)
        finally:
            if isolation_control is not None:
                try:
                    isolation_control.close()
                except OSError as exc:
                    print(f"无法清理现场隔离退出端点：{exc}", file=sys.stderr, flush=True)
            glog.close()
            if desktops is not None:
                desktops.close_logs()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)
