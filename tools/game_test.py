#!/usr/bin/env python3
# ******************************************************************************
# Copyright (c) 2026 Masters of Albion Reforged developers
# ******************************************************************************
"""Test the mod DLLs in the real game on Linux, with Proton and with no user.

    python3 tools/game_test.py [--keep] [--dll-root <folder with the mod projects>]

The test does not change the game folder, the saves or the Proton prefix of the user. It makes a sandbox with its own
prefix, a copy of the saves, a virtual display (Xvfb) and an audio server with no sound. The large data folder of the
game is a link, so the sandbox is small. The test then continues the save, uses the mouse, and asks the inspector mod
for the state of each mod. The screenshots and the logs go to the folder `out` of the sandbox.

It needs: the linux-release builds of all the mods, Xvfb, ffmpeg, libXtst, pipewire, the game, Proton - Experimental
and SteamLinuxRuntime_4. Steam does not have to run. The exit code is 0 only if each check passes.
"""

import argparse
import ctypes
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import install

PROJECTS = Path(__file__).resolve().parents[2]
SANDBOX = Path.home() / ".local/share/masters-of-albion/game-test-auto"
DLLS = {
    "version.dll": "mod_loader",
    "improved_camera.dll": "improved_camera",
    "better_skybox.dll": "better_skybox",
    "inspector.dll": "inspector",
}
COPIED = ("moa.exe", "UnityPlayer.dll", "GameAssembly.dll", "baselib.dll")
PORT = 47900
WIDTH, HEIGHT = 1280, 720
CONTINUE_BUTTON = (639, 569)
SAFE_MODE_OK = (639, 430)
USER = "drive_c/users/steamuser/AppData"
SAVES = USER + "/LocalLow/22cans/MOA"
MODS = USER + "/Local/MastersOfAlbionReforged"
# The pitch of the camera is off by default. The test of the sky needs it to look up.
SETTINGS = {
    "frameHook": True,
    "liveReload": True,
    "overlay": {"enabled": True},
    "camera": {"enabled": True, "pitch": True},
    "moon": {"enabled": True},
    "sky": {"enabled": True},
    "inspector": {"enabled": True, "port": PORT},
}
AUDIO = """
context.properties = { core.daemon = true core.name = pipewire-0 support.dbus = false }
context.spa-libs = { audio.convert.* = audioconvert/libspa-audioconvert support.* = support/libspa-support }
context.modules = [
 { name = libpipewire-module-protocol-native } { name = libpipewire-module-metadata }
 { name = libpipewire-module-spa-node-factory } { name = libpipewire-module-client-node }
 { name = libpipewire-module-adapter } { name = libpipewire-module-link-factory }
 { name = libpipewire-module-session-manager } { name = libpipewire-module-access }
]
context.objects = [
 { factory = spa-node-factory args = { factory.name = support.node.driver node.name = Dummy-Driver
   node.group = pipewire.dummy priority.driver = 20000 } }
 { factory = adapter args = { factory.name = support.null-audio-sink node.name = silent media.class = Audio/Sink
   audio.position = [ FL FR ] object.linger = true } }
]
"""


def query(name: str, params=None, timeout=30.0):
    with socket.create_connection(("127.0.0.1", PORT), timeout=timeout) as connection:
        connection.sendall(
            (
                json.dumps({"id": 1, "query": name, "params": params or {}}) + "\n"
            ).encode()
        )
        data = b""
        while not data.endswith(b"\n"):
            part = connection.recv(1 << 20)
            if not part:
                raise ConnectionError("the game closed the connection")
            data += part
    answer = json.loads(data)
    if not answer.get("ok"):
        raise RuntimeError(f"{name}: {answer.get('error')}")
    return answer["result"]


def call(class_name: str, method: str, *args, namespace="", static=False):
    return query(
        "objects.call",
        {
            "namespace": namespace,
            "class": class_name,
            "method": method,
            "args": list(args),
            "static": static,
        },
    )


def wait(condition, seconds: float, step=1.0) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            if condition():
                return True
        except (OSError, RuntimeError, ValueError, KeyError, StopIteration):
            pass  # The game does not answer while it loads.
        time.sleep(step)
    return False


class Mouse:
    """The mouse of the virtual display, with the XTEST extension. 1 left, 2 middle, 3 right, 4 and 5 the wheel."""

    def __init__(self, display: str):
        self.x11, self.test = ctypes.CDLL("libX11.so.6"), ctypes.CDLL("libXtst.so.6")
        self.x11.XOpenDisplay.restype = ctypes.c_void_p
        self.display = ctypes.c_void_p(self.x11.XOpenDisplay(display.encode()))

    def move(self, x, y):
        self.test.XTestFakeMotionEvent(self.display, -1, int(x), int(y), 0)
        self.x11.XFlush(self.display)

    def button(self, number, down):
        self.test.XTestFakeButtonEvent(self.display, number, int(down), 0)
        self.x11.XFlush(self.display)

    def click(self, place):
        self.move(*place)
        time.sleep(0.3)
        self.button(1, True)
        time.sleep(0.12)
        self.button(1, False)

    def wheel(self, number, count):
        for _ in range(count):
            self.button(number, True)
            self.button(number, False)
            time.sleep(0.15)
        time.sleep(1.5)

    def drag(self, number, start, end, steps=30):
        self.move(*start)
        time.sleep(0.4)
        self.button(number, True)
        time.sleep(0.2)
        for i in range(1, steps + 1):
            self.move(*(a + (b - a) * i / steps for a, b in zip(start, end)))
            time.sleep(0.03)
        time.sleep(0.3)
        self.button(number, False)
        time.sleep(1.2)


class Session:
    def __init__(self, game: Path, root: Path, dll_root: Path):
        self.source, self.root, self.dll_root = game, root, dll_root
        self.game, self.compat, self.out = root / "game", root / "compat", root / "out"
        self.prefix = self.compat / "pfx"
        self.audio = root / "audio"
        self.children = []
        self.display = ""
        self.failed = []

    def check(self, name: str, passed, detail="") -> None:
        print(
            f"{'PASS' if passed else 'FAIL'}  {name}{'  ' + str(detail) if detail != '' else ''}",
            flush=True,
        )
        if not passed:
            self.failed.append(name)

    def start(self, command, log: str, env=None, **options):
        with (self.out / log).open("wb") as file:
            child = subprocess.Popen(
                command,
                stdout=file,
                stderr=file,
                env=env,
                start_new_session=True,
                **options,
            )
        self.children.append(child)
        return child

    def environment(self) -> dict:
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("WAYLAND_DISPLAY", "XAUTHORITY", "WINEDLLOVERRIDES")
        }
        app = install.STEAM_APP
        env.update(
            DISPLAY=self.display,
            STEAM_COMPAT_DATA_PATH=str(self.compat),
            STEAM_COMPAT_CLIENT_INSTALL_PATH=str(
                Path.home() / ".steam/debian-installation"
            ),
            STEAM_COMPAT_INSTALL_PATH=str(self.game),
            STEAM_COMPAT_APP_ID=app,
            SteamAppId=app,
            SteamGameId=app,
            STEAM_COMPAT_MOUNTS=f"{self.source.parents[2]}:{self.root}",
            PULSE_SERVER=f"unix:{self.audio}/run/pulse/native",
            PIPEWIRE_REMOTE=f"{self.audio}/run/pipewire-0",
        )
        return env

    def proton(self, *command) -> list:
        common = self.source.parent
        return [
            str(common / "SteamLinuxRuntime_4/run"),
            "--",
            str(common / "Proton - Experimental/proton"),
            "waitforexitandrun",
            *command,
        ]

    def make_files(self) -> None:
        for folder in (self.game / "mods", self.compat, self.out, self.audio / "run"):
            folder.mkdir(parents=True)
        (self.audio / "run").chmod(0o700)
        (self.audio / "null.conf").write_text(AUDIO, encoding="utf-8")
        # The exe and the DLLs are copies: Windows programs find their folder from the real path of the exe.
        for item in self.source.iterdir():
            if item.name in COPIED:
                shutil.copyfile(item, self.game / item.name)
            elif item.name not in ("mods", "version.dll"):
                (self.game / item.name).symlink_to(item)
        (self.game / "steam_appid.txt").write_text(install.STEAM_APP, encoding="utf-8")
        for dll, project in DLLS.items():
            folder = self.game if dll == "version.dll" else self.game / "mods"
            shutil.copyfile(
                self.dll_root / project / "build/linux-release" / dll, folder / dll
            )

    def start_services(self) -> None:
        read, write = os.pipe()
        self.start(
            [
                "Xvfb",
                "-displayfd",
                str(write),
                "-screen",
                "0",
                f"{WIDTH}x{HEIGHT}x24",
                "-nolisten",
                "tcp",
            ],
            "xvfb.log",
            pass_fds=(write,),
        )
        os.close(write)
        with os.fdopen(read) as pipe:
            self.display = ":" + pipe.readline().strip()
        env = {k: v for k, v in os.environ.items() if k != "DBUS_SESSION_BUS_ADDRESS"}
        env["XDG_RUNTIME_DIR"] = str(self.audio / "run")
        self.start(
            ["pipewire", "-c", str(self.audio / "null.conf")], "pipewire.log", env
        )
        time.sleep(1)
        self.start(["pipewire-pulse"], "pipewire-pulse.log", env)
        self.start(["wireplumber"], "wireplumber.log", env)

    def make_prefix(self) -> None:
        with (self.out / "prefix.log").open("wb") as log:
            subprocess.run(
                self.proton("cmd", "/c", "exit"),
                env=self.environment(),
                cwd=self.game,
                stdout=log,
                stderr=log,
                timeout=300,
                check=False,
            )
        registry = self.prefix / "user.reg"
        if not wait(
            lambda: registry.is_file() and not install.prefix_in_use(registry), 60
        ):
            sys.exit(f"Proton did not make the prefix: see {self.out / 'prefix.log'}")
        # The same override as `install.py install` writes for the user.
        text = registry.read_text(encoding="utf-8", errors="surrogateescape")
        registry.write_text(
            install.with_override(text), encoding="utf-8", errors="surrogateescape"
        )
        saves = install.prefix_registry(self.source).parent / SAVES
        target = self.prefix / SAVES
        target.mkdir(parents=True, exist_ok=True)
        for file in (*saves.glob("*.dat"), saves / "prefs.txt"):
            shutil.copyfile(file, target / file.name)
        # A virtual display has no vertical blank. With VSync the unscaled time of Unity stops there, and the loading
        # screen of the game never ends.
        prefs = target / "prefs.txt"
        prefs.write_text(
            prefs.read_text(encoding="utf-8").replace("VSync=1", "VSync=0"),
            encoding="utf-8",
        )
        (self.prefix / MODS).mkdir(parents=True, exist_ok=True)
        (self.prefix / MODS / "mods.json").write_text(
            json.dumps(SETTINGS, indent=2), encoding="utf-8"
        )

    def log_text(self) -> str:
        return "\n".join(
            file.read_text(encoding="utf-8", errors="replace")
            for file in sorted((self.prefix / MODS / "logs").glob("mod-loader-*.log"))
        )

    def picture(self, name: str) -> bytes:
        file = self.out / f"{name}.png"
        grab = [
            "ffmpeg",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "x11grab",
            "-video_size",
            f"{WIDTH}x{HEIGHT}",
            "-i",
            self.display,
            "-frames:v",
            "1",
        ]
        subprocess.run([*grab, str(file)], check=True)
        return subprocess.run(
            [
                "ffmpeg",
                "-loglevel",
                "error",
                "-i",
                str(file),
                "-vf",
                "scale=64:36",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "-",
            ],
            check=True,
            capture_output=True,
        ).stdout

    def play(self) -> None:
        self.start(
            self.proton(
                "./moa.exe",
                "-force-d3d11",
                "-screen-fullscreen",
                "0",
                "-screen-width",
                str(WIDTH),
                "-screen-height",
                str(HEIGHT),
            ),
            "game.log",
            self.environment(),
            cwd=self.game,
        )
        started = wait(lambda: "and is stable" in self.log_text(), 240)
        self.check("the loader starts and the game is stable", started)
        if not started:
            return
        mods = query("mods.status")
        self.check(
            "the three mod DLLs load",
            [d["state"] for d in mods["dlls"]] == ["loaded"] * 3,
        )
        dump = query("dump.run", timeout=180)
        query("ping")
        self.check(
            "the inspector dumps the types and the game stays alive",
            dump["classes"] > 10000,
            dump["classes"],
        )

        mouse = Mouse(self.display)
        time.sleep(20)
        mouse.click(
            SAFE_MODE_OK
        )  # The text of Safe Mode, if the last run of the game did not end correctly.
        time.sleep(2)
        mouse.click(CONTINUE_BUTTON)
        in_town = wait(lambda: self.mod("camera")["active"], 420, 3)
        self.check("the save loads and the camera mod is active", in_town)
        self.picture("town")
        if not in_town:
            return
        time.sleep(8)
        self.check_camera(mouse)
        self.check_sky(mouse)
        self.check_settings()
        for name in ("camera", "moon", "inspector"):
            mod = self.mod(name)
            self.check(f"{name}: no errors", mod["errors"] == 0, mod["lastError"])
        sky = self.mod("moon")["sky"]
        self.check(
            "sky: active, no errors",
            sky["active"] and sky["errors"] == 0,
            sky["lastError"],
        )

    @staticmethod
    def mod(name: str) -> dict:
        return next(
            m for m in query("mods.status", timeout=20)["mods"] if m["name"] == name
        )

    def check_camera(self, mouse: Mouse) -> None:
        def state():
            return query("camera.state")

        first = state()
        mouse.drag(2, (640, 400), (840, 400))
        turned = state()
        self.check(
            "camera: the middle button turns",
            abs(turned["direction"] - first["direction"]) > 5,
            f"{first['direction']:.1f} -> {turned['direction']:.1f}",
        )
        mouse.drag(2, (640, 400), (640, 300))
        pitched = state()
        self.check(
            "camera: the middle button changes the pitch",
            abs(pitched["viewElevationDegrees"] - turned["viewElevationDegrees"]) > 3,
            f"{turned['viewElevationDegrees']:.1f} -> {pitched['viewElevationDegrees']:.1f}",
        )
        mouse.drag(2, (640, 300), (640, 560))
        mouse.move(640, 380)
        mouse.wheel(4, 4)
        near = state()["stage"]
        mouse.wheel(5, 8)
        far = state()["stage"]
        self.check(
            "camera: the wheel zooms", far > near + 0.3, f"{near:.2f} -> {far:.2f}"
        )
        before = state()["focus"]
        mouse.drag(3, (800, 450), (600, 530), 40)
        after = state()["focus"]
        moved = sum((a - b) ** 2 for a, b in zip(before, after)) ** 0.5
        self.check(
            "camera: the right button drags the land",
            moved > 5 and "land grip at" in self.log_text(),
            f"{moved:.1f} units",
        )
        self.picture("camera")

    def check_sky(self, mouse: Mouse) -> None:
        call("DayNight", "SetTimeOfDay", 0.0, True)
        for _ in range(2):
            mouse.drag(2, (640, 600), (640, 100))
        mouse.move(640, 690)
        pictures = {}
        for name, theme in (("evil", -1), ("good", 1)):
            query("sky.theme", {"theme": theme, "snap": True})
            time.sleep(5)
            pictures[name] = self.picture(f"sky-{name}")
        query("sky.skybox", {"on": False})
        time.sleep(5)
        pictures["game"] = self.picture("sky-game")
        query("sky.skybox", {"on": True})
        query("sky.theme", {"theme": None, "snap": True})
        state = query("sky.state")
        self.check(
            "sky: the bundle and the shader work",
            state["shaderSupported"]
            and state["skybox"]["swapped"]
            and state["moon"]["swapped"]
            and not state["error"],
            state["error"],
        )

        def top(name):  # The upper quarter of the picture is sky.
            data = pictures[name][: 64 * 9 * 3]
            return [sum(data[i::3]) / (len(data) / 3) for i in range(3)]

        for a, b in (("evil", "good"), ("evil", "game"), ("good", "game")):
            difference = sum(abs(p - q) for p, q in zip(top(a), top(b)))
            self.check(
                f"sky: the {a} sky and the {b} sky look different",
                difference > 3,
                f"{difference:.1f}",
            )
        call("DayNight", "SetTimeOfDay", 12.0, True)

    def check_settings(self) -> None:
        edit = {"section": "moon", "key": "enabled", "save": False}
        query("overlay.edit", {**edit, "value": False})
        off = wait(lambda: not self.mod("moon")["active"], 10)
        query("overlay.edit", {**edit, "value": True})
        self.check(
            "menu bar: a field turns the moon mod off and on",
            off and wait(lambda: self.mod("moon")["active"], 10),
        )
        file = self.prefix / MODS / "mods.json"
        settings = json.loads(file.read_text(encoding="utf-8"))
        settings["camera"]["maxTiltDegrees"] = 60
        file.write_text(json.dumps(settings, indent=2), encoding="utf-8")
        self.check(
            "live reload: a change of mods.json works",
            wait(
                lambda: (
                    query("camera.state")["mod"]["settings"]["maxTiltDegrees"] == 60
                ),
                15,
            ),
        )
        query("overlay.pin", {"pinned": True})
        time.sleep(3)
        overlay = query("mods.status")["overlay"]
        self.picture("menu-bar")
        self.check(
            "menu bar: it draws",
            overlay["visible"] and overlay["framesDrawn"] > 0 and not overlay["failed"],
            overlay["api"],
        )

    def quit_game(self) -> None:
        registry = self.prefix / "user.reg"
        try:
            call("Application", "Quit", namespace="UnityEngine", static=True)
        except (OSError, RuntimeError, ValueError):
            pass
        ended = wait(lambda: not install.prefix_in_use(registry), 90)
        log = self.log_text()
        self.check(
            "the game quits and the mods stop correctly",
            ended and "the game quits" in log,
        )
        bad = [
            line
            for line in log.splitlines()
            if "[error]" in line or "[critical]" in line
        ]
        self.check(
            "the log of the loader has no errors", not bad, bad[0] if bad else ""
        )
        if (self.prefix / MODS / "logs").is_dir():
            shutil.copytree(
                self.prefix / MODS / "logs", self.out / "logs", dirs_exist_ok=True
            )

    def stop(self) -> None:
        for child in reversed(self.children):
            if child.poll() is None:
                os.killpg(child.pid, signal.SIGTERM)
                try:
                    child.wait(15)
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid, signal.SIGKILL)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--game", type=Path, default=install.DEFAULT_GAME, help="the folder of the game"
    )
    parser.add_argument(
        "--dll-root",
        type=Path,
        default=PROJECTS,
        help="the folder with the mod projects",
    )
    parser.add_argument(
        "--keep",
        action="store_true",
        help="keep the prefix and the game files of the sandbox",
    )
    args = parser.parse_args()
    if install.WINDOWS:
        sys.exit("this test is for Linux")
    if install.game_is_running():
        sys.exit(
            "moa.exe runs: quit the game first, because the test uses the same port"
        )
    if not (install.prefix_registry(args.game).parent / SAVES / "save.dat").is_file():
        sys.exit("the test needs a save: play the game with Steam until it saves")
    if SANDBOX.exists():
        if install.prefix_in_use(SANDBOX / "compat/pfx/user.reg"):
            sys.exit(f"a test uses {SANDBOX}")
        shutil.rmtree(SANDBOX)  # rmtree does not go into the links to the game.
    session = Session(args.game.resolve(), SANDBOX, args.dll_root)
    try:
        session.make_files()
        session.start_services()
        session.make_prefix()
        try:
            session.play()
        except (OSError, RuntimeError, ValueError, KeyError) as error:
            session.check(
                "the test runs to its end", False, f"{type(error).__name__}: {error}"
            )
        session.quit_game()
    finally:
        session.stop()
    if not args.keep:
        shutil.rmtree(session.game)
        shutil.rmtree(session.compat)
    print(
        f"\n{'FAILED: ' + ', '.join(session.failed) if session.failed else 'all the checks passed'}\n"
        f"pictures and logs: {session.out}"
    )
    return 1 if session.failed else 0


if __name__ == "__main__":
    sys.exit(main())
