import os, glob, shutil
from setuptools import setup, Extension
from Cython.Build import cythonize

MODULES = ["studio_core", "gdrive_ops", "engine_core", "license_api", "rf_shield"]
extensions = [Extension(m, [f"{m}.py"]) for m in MODULES]

setup(
    name="rootfilm_core_native",
    ext_modules=cythonize(
        extensions,
        compiler_directives={
            "language_level": "3",
            "boundscheck": True,
            "wraparound": True,
            "binding": True,
        },
        annotate=False,
    ),
    script_args=["build_ext", "--inplace"],
)

for m in MODULES:
    so_hits = glob.glob(f"{m}*.so")
    if not so_hits:
        raise RuntimeError(f"Khong thay tep nhi phan .so cho {m}!")
    for junk in (f"{m}.py", f"{m}.c"):
        if os.path.exists(junk):
            os.remove(junk)

if os.path.isdir("build"):
    shutil.rmtree("build", ignore_errors=True)
print(">>> CYTHON COMPILE DONE:", [glob.glob(f"{m}*.so")[0] for m in MODULES])
