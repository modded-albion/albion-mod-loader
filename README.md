# Masters of Albion mod loader

A proxy `version.dll` for Masters of Albion that allows for mod loading.

## Build

Requirements: Visual Studio with the C++ tools, and the vcpkg checkout of Masters of Albion Reforged.

```bat
git -c protocol.file.allow=always submodule update --init
tools\preset.bat x64-release
```

## Build and test on Linux

The result is the same Windows DLL. The compiler is clang-cl, and Wine runs the tests. The README of `common` lists the
tools that the build needs.

```
tools/preset.sh linux-release all
```

## Tests

`ctest --preset x64-release` runs the GoogleTest tests

### The test in the game (Linux)

`python3 tools/game_test.py` tests all the mod DLLs in the real game with Proton. It needs no user: it makes a sandbox
with its own prefix, a copy of the saves and a virtual display, continues the save, uses the mouse and checks the state
of each mod. It does not change the game folder or the saves of the user. Build all the mods first.

## How to install

The install changes the Steam game, so only the user starts it. `tools/install.py` does it:

```bat
python tools\install.py status
python tools\install.py install                      (build\x64-release\version.dll -> <game>\version.dll)
python tools\install.py mods add <path>\improved_camera.dll
python tools\install.py mods list
python tools\install.py mods remove improved_camera.dll
python tools\install.py uninstall
python tools\install.py --self-test                  (a test on a temporary folder; no game folder changes)
```

### Linux and Proton

Use `python3 tools/install.py` with the same commands. Wine uses its own `version.dll` before the one in the game folder,
so `install` also writes a DLL override for `moa.exe` into the Proton prefix of the game, and `uninstall` removes it.
Start the game one time with Steam before the install, and quit it. `install.py proton status` shows the override. Steam
makes a new prefix if you delete the old one: then do `install.py proton enable` again. `MOA_GAME` gives another game
folder.
