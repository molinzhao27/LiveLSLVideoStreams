"""Run from the package root: python -m unittest discover -s scripts/tests -t scripts."""
import os
from pathlib import Path

# The integration streams are local. Find them even with all LANs disconnected;
# this configuration applies only to the test process, never the recorder.
os.environ.setdefault("LSLAPICFG", str(Path(__file__).with_name("lsl_api.cfg")))
