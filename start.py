"""Install the Pi client and keep its Mac connection open."""
import argparse
import fcntl
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import tempfile
import time
from urllib import request


HERE = Path(__file__).resolve().parent
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
       "-o", "ConnectTimeout=7", "-o", "ControlPath=none"]
INSTALL = '$HOME/.local/share/pi-voice-panel'


def stop(process):
    if process and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=6)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def main():
    parser = argparse.ArgumentParser(description="Start the Mac bridge and connect to the Raspberry Pi.")
    parser.add_argument("destination", help="SSH target, such as pi@raspberrypi.local or an SSH host alias")
    args = parser.parse_args()
    if args.destination.startswith("-") or any(char.isspace() for char in args.destination):
        parser.error("enter a single SSH destination")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    lock_path = Path(tempfile.gettempdir()) / "pi-voice-panel.lock"
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("语音面板已经在运行。", flush=True)
            return 0
        return run(args.destination)


def run(destination):
    with tempfile.TemporaryDirectory(prefix="pi-voice-mac-") as name:
        directory = Path(name)
        key = secrets.token_hex(32)
        key_file = directory / "bridge.key"
        key_file.write_text(key)
        key_file.chmod(0o600)
        print("正在读取面板文件并连接树莓派…", flush=True)
        with (HERE / "pi_panel.py").open("rb") as source:
            subprocess.run(
                SSH + [destination, f'umask 077; mkdir -p "{INSTALL}" && '
                       f'cat > "{INSTALL}/pi_panel.upload" && '
                       f'mv "{INSTALL}/pi_panel.upload" "{INSTALL}/pi_panel.py"'],
                stdin=source, check=True,
            )
        bridge = subprocess.Popen(
            [sys.executable, str(HERE / "mac_bridge.py"), "--key-file", str(key_file)],
        )
        tunnel = None
        try:
            probe = request.Request("http://127.0.0.1:47630/health",
                                    headers={"Authorization": f"Bearer {key}"})
            for _ in range(30):
                if bridge.poll() is not None:
                    raise RuntimeError("Mac bridge failed to start")
                try:
                    with request.urlopen(probe, timeout=0.25):
                        break
                except OSError:
                    time.sleep(0.1)
            else:
                raise RuntimeError("Mac bridge did not respond")
            subprocess.run(
                SSH + [destination, f'umask 077; cat > "{INSTALL}/bridge.upload" && '
                       f'mv "{INSTALL}/bridge.upload" "{INSTALL}/bridge.key"'],
                input=key.encode(), check=True,
            )
            print("正在建立隧道，请保持这个终端窗口打开。", flush=True)
            while bridge.poll() is None:
                tunnel = subprocess.Popen(
                    SSH + ["-tt", "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=15",
                           "-o", "ServerAliveCountMax=3", "-R", "127.0.0.1:47631:127.0.0.1:47630",
                           destination, f'echo "SSH 隧道已连接。"; export DISPLAY=:0 XDG_RUNTIME_DIR=/run/user/$(id -u); '
                                        f'nohup /usr/bin/python3 "{INSTALL}/pi_panel.py" '
                                        f'</dev/null >>"{INSTALL}/panel.log" 2>&1 & exec sleep infinity'],
                    stdin=subprocess.DEVNULL,
                )
                status = tunnel.wait()
                if status == 0:
                    return 0
                if bridge.poll() is None:
                    print("树莓派连接中断，5 秒后自动重连。", flush=True)
                    time.sleep(5)
            raise RuntimeError("Mac 桥接已退出")
        finally:
            stop(tunnel)
            stop(bridge)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"无法启动语音助手：{exc}", file=sys.stderr)
        sys.exit(1)
