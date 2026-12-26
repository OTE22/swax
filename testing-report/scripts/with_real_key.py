"""Runs a command with the user's own OpenRouter key in its environment and a separate swax home. The key is never printed."""
import os,subprocess,sys; sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
from swarm import auth
k=auth.key_for("openrouter","OPENROUTER_API_KEY","API_KEY"); h=os.environ.get("SWAX_TEST_HOME") or os.path.abspath("realhome"); os.makedirs(h,exist_ok=True)
e={**os.environ,"OPENROUTER_API_KEY":k,"SWAX_HOME":h,"SWAX_USER_HOME":h,"INCLUDE_HOME_SKILLS":"0","PYTHONUTF8":"1"}
sys.exit(subprocess.run(sys.argv[1:],env=e).returncode)
