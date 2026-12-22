"""Load the DLLs of the package using only what the package itself depends on."""

import ctypes
import os

bindir = os.path.join(os.environ["PREFIX"], "Library", "bin")
os.add_dll_directory(bindir)

for name in (
    "interpkernel",
    "medcoupling",
    "medcouplingremapper",
    "medicoco",
    "medloader",
    "medpartitionercpp",
    "renumbercpp",
    "paramedmem",
    # not used by the Python modules, so importing those does not cover it
    "paramedloader",
):
    ctypes.WinDLL(os.path.join(bindir, name + ".dll"))
    print("loaded", name + ".dll")
