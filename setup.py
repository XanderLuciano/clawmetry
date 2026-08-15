import re
from setuptools import setup, find_packages

with open("README.md", "r", encoding="utf-8") as f:
    long_description = f.read()

# Single source of truth: __version__ in dashboard.py
with open("dashboard.py", "r", encoding="utf-8") as f:
    version = re.search(r'__version__\s*=\s*"(.+?)"', f.read()).group(1)

setup(
    name="clawscope",
    version=version,
    description="ClawScope - Real-time observability for 12 AI agent runtimes (OpenClaw, NVIDIA NemoClaw, Claude Code, Codex & more)",
    long_description=long_description,
    long_description_content_type="text/markdown",
    author="Xander Luciano",
    url="https://github.com/XanderLuciano/clawlytics",
    # dashboard.py stays a top-level module so `python -m dashboard` and
    # existing import-paths keep working. routes/ and helpers/ are top-level
    # packages it imports at module load; they must ship in the wheel.
    py_modules=["dashboard"],
    packages=find_packages() + ["routes", "helpers"],
    # static/ and templates/ now live INSIDE the clawscope package so they
    # ship via package_data (wheel-safe). Flask is configured in dashboard.py
    # to find them via os.path.dirname(clawscope.__file__).
    package_data={
        "clawscope": [
            "resources/*.sh",
            "py.typed",
            "static/**/*",
            "static/**/*.*",
            # v2 React SPA bundle (pre-built by `cd frontend && npm run build`
            # before publishing). Shipped inside the wheel so end users never
            # see a Node toolchain.
            "static/v2/dist/index.html",
            "static/v2/dist/assets/*",
            "templates/**/*",
            "templates/**/*.*",
        ],
        "routes":  ["*.py"],
        "helpers": ["*.py"],
        "clawscope.v2": ["*.py"],
    },
    include_package_data=True,
    python_requires=">=3.8",
    install_requires=[
        "flask>=2.0,<4",
        "waitress>=2.0",
        "cryptography>=3.0",
        # Local store at ~/.clawscope/clawmetry.duckdb. Holds events,
        # sessions, memory, heartbeats, system snapshots, traces. ~14 MB
        # wheel; columnar storage gives 10–100× speed vs SQLite for the
        # dashboard's GROUP BY/time-window workloads (epic #964).
        "duckdb>=0.10",
        # Cloud cold-data relay tunnel (epic #964 phase 3b). ~100 KB pure
        # Python. Was previously in extras_require["relay"]; the opt-in
        # made cloud users silently miss the relay. Now base install so
        # `pip install clawscope && clawscope connect` "just works".
        "websocket-client>=1.6",
    ],
    extras_require={
        "otel": ["opentelemetry-proto>=1.20.0", "protobuf>=4.21.0"],
        # Kept for back-compat with `pip install clawscope[relay]` calls
        # in old install scripts. No-op in 0.12.166+.
        "relay": [],
    },
    entry_points={
        "console_scripts": [
            "clawscope=clawscope.cli:main",
            # legacy: "clawscope=dashboard:main",
        ],
    },
    classifiers=[
        "Development Status :: 4 - Beta",
        "Intended Audience :: Developers",
        "License :: OSI Approved :: MIT License",
        "Programming Language :: Python :: 3",
        "Programming Language :: Python :: 3.8",
        "Programming Language :: Python :: 3.9",
        "Programming Language :: Python :: 3.10",
        "Programming Language :: Python :: 3.11",
        "Programming Language :: Python :: 3.12",
        "Topic :: Software Development :: Quality Assurance",
        "Topic :: System :: Monitoring",
    ],
    keywords="clawscope openclaw moltbot dashboard observability ai agent monitoring opentelemetry",
    license="MIT",
    project_urls={
        "Homepage": "https://clawmetry.com",
        "Bug Reports": "https://github.com/XanderLuciano/clawlytics/issues",
        "Source": "https://github.com/XanderLuciano/clawlytics",
    },
)
