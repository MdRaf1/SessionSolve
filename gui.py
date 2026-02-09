import streamlit as st
import json
import os
import time
import shutil
import tempfile
import subprocess
import signal
import git  # GitPython
from github import Github, Auth  # PyGithub
from urllib.parse import urlparse
from google import genai
from google.genai import types
from pydantic import BaseModel, Field
from typing import List
import re

# --- CONFIGURATION ---
DEFAULT_API_KEY = os.environ.get("GEMINI_API_KEY", "")

# --- HELPERS: FILE & GIT ---
IGNORED_DIRS = {'.git', 'node_modules', '__pycache__', 'dist', 'build', '.vscode', '.idea', 'venv', 'env'}
ALLOWED_EXTENSIONS = {'.js', '.jsx', '.ts', '.tsx', '.py', '.html', '.css', '.json', '.java', '.cpp'}

def get_repo_name(url):
    """Extracts 'owner/repo' from https://github.com/owner/repo"""
    parsed = urlparse(url)
    path = parsed.path.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    return path

def clone_repo(repo_url, token=None):
    """Clones the repo into a temp dir. Returns path."""
    temp_dir = tempfile.mkdtemp()
    try:
        if token and "@" not in repo_url:
            # Inject token into URL for auth: https://TOKEN@github.com/...
            auth_url = repo_url.replace("https://", f"https://{token}@")
            git.Repo.clone_from(auth_url, temp_dir)
        else:
            git.Repo.clone_from(repo_url, temp_dir)
        return temp_dir
    except Exception as e:
        if os.path.exists(temp_dir):
            shutil.rmtree(temp_dir)
        raise e

# --- HELPERS: VISUAL VERIFICATION ---
def detect_server_command(project_path):
    """Auto-detect how to start the project's dev server."""
    pkg_json = os.path.join(project_path, "package.json")
    if os.path.exists(pkg_json):
        try:
            with open(pkg_json, "r") as f:
                pkg = json.load(f)
            scripts = pkg.get("scripts", {})
            # Prefer dev, then start
            if "dev" in scripts:
                return "npm run dev", True
            if "start" in scripts:
                return "npm start", True
        except Exception:
            pass
    # Fallback: try python http.server for static HTML projects
    index_html = os.path.join(project_path, "index.html")
    if os.path.exists(index_html):
        return "python3 -m http.server 8080", False
    return None, False


def start_local_server(project_path):
    """Start a local dev server as a background process. Returns (process, port) or (None, None)."""
    cmd, is_npm = detect_server_command(project_path)
    if not cmd:
        return None, None

    port = 8080  # default fallback
    env = os.environ.copy()

    if is_npm:
        # Many frameworks use PORT env var
        env["PORT"] = "8080"
        env["BROWSER"] = "none"  # Prevent auto-opening browser

    try:
        proc = subprocess.Popen(
            cmd, shell=True, cwd=project_path, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            preexec_fn=os.setsid  # Create new process group for clean kill
        )
        # Give the server time to start
        time.sleep(4)
        return proc, port
    except Exception:
        return None, None


def stop_local_server(proc):
    """Gracefully stop the background server process."""
    if proc is None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        proc.wait(timeout=5)
    except Exception:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            pass


def ensure_playwright_available(project_path):
    """Ensure Playwright is available for the capture script in the given directory.
    For cloned repos or temp dirs that may not have node_modules, this installs
    playwright locally and ensures browsers are downloaded."""
    node_modules_pw = os.path.join(project_path, "node_modules", "playwright")
    if os.path.exists(node_modules_pw):
        return  # Already available

    try:
        # Install playwright as a local dependency in the project
        subprocess.run(
            ["npm", "install", "playwright"],
            cwd=project_path, capture_output=True, text=True, timeout=120
        )
        # Install chromium browser binary
        subprocess.run(
            ["npx", "playwright", "install", "chromium"],
            cwd=project_path, capture_output=True, text=True, timeout=120
        )
    except Exception:
        pass  # Best-effort; the capture will fail gracefully if this doesn't work


def run_playwright_and_capture(project_path, test_code, port=8080, verification_script=""):
    """
    Runs a Playwright capture script against the local server and takes a screenshot.
    If a Gemini-generated verification_script is provided, it replaces placeholders and
    executes that (which replays user actions before screenshotting). Otherwise falls back
    to a static page-load screenshot.
    Returns the screenshot path or None.
    """
    tests_dir = os.path.join(project_path, "tests")
    os.makedirs(tests_dir, exist_ok=True)
    screenshot_path = os.path.join(project_path, "fix_verification.png")
    safe_screenshot_path = screenshot_path.replace(os.sep, "/")

    if verification_script and verification_script.strip():
        # Use the Gemini-generated interactive capture script
        capture_script = verification_script.replace("PORT", str(port)).replace(
            "SCREENSHOT_PATH", safe_screenshot_path
        )
    else:
        # Fallback: static page-load screenshot
        capture_script = f"""
const {{ chromium }} = require('playwright');

(async () => {{
    const browser = await chromium.launch({{ headless: true }});
    const page = await browser.newPage();
    try {{
        await page.goto('http://localhost:{port}', {{ waitUntil: 'networkidle', timeout: 15000 }});
        await page.waitForTimeout(2000);
        await page.screenshot({{ path: '{safe_screenshot_path}', fullPage: true }});
    }} catch (e) {{
        await page.screenshot({{ path: '{safe_screenshot_path}', fullPage: true }});
    }} finally {{
        await browser.close();
    }}
}})();
"""

    capture_file = os.path.join(tests_dir, "_capture_screenshot.js")
    with open(capture_file, "w", encoding="utf-8") as f:
        f.write(capture_script)

    # Ensure Playwright is available in this directory
    ensure_playwright_available(project_path)

    # Run the capture script with Node
    try:
        subprocess.run(
            ["node", capture_file],
            cwd=project_path, capture_output=True, text=True, timeout=30
        )
    except Exception:
        pass

    # Cleanup helper script
    try:
        os.remove(capture_file)
    except Exception:
        pass

    if os.path.exists(screenshot_path):
        return screenshot_path
    return None


def gemini_verify_screenshot(client, screenshot_path, bug_summary):
    """
    Sends the post-fix screenshot to Gemini and asks if the bug is resolved.
    Returns (verified: bool, explanation: str).
    """
    try:
        uploaded = client.files.upload(file=screenshot_path)
        while uploaded.state.name == "PROCESSING":
            time.sleep(1)
            uploaded = client.files.get(name=uploaded.name)

        prompt = (
            f"You are a QA verification agent. The original bug was: '{bug_summary}'. "
            "This screenshot was taken AFTER the fix was applied and a Playwright script "
            "replayed the user's original actions (e.g. clicking buttons, interacting with the UI) "
            "to reproduce the scenario from the bug video. "
            "Does this screenshot show the EXPECTED correct behavior after those interactions? "
            "For example, if the bug was 'counter does not increment', the screenshot should show "
            "a non-zero counter value after clicking. "
            "Respond with ONLY a JSON object: "
            '{"verified": true, "reason": "..."} or {"verified": false, "reason": "..."}'
        )

        response = client.models.generate_content(
            model="gemini-3-flash-preview",
            contents=[uploaded, prompt],
            config=types.GenerateContentConfig(
                response_mime_type="application/json"
            )
        )

        data = json.loads(response.text)
        return data.get("verified", False), data.get("reason", "No reason provided.")
    except Exception as e:
        return False, f"Verification error: {e}"


def run_visual_verification(project_path, test_code, bug_summary, gemini_key, port=8080, verification_script=""):
    """
    Full visual verification pipeline:
    1. Start local server
    2. Run Playwright capture script (interactive if verification_script provided)
    3. Gemini double-check the screenshot
    Returns (verified, reason, screenshot_path).
    """
    proc, detected_port = start_local_server(project_path)
    actual_port = detected_port or port
    screenshot_path = None

    try:
        screenshot_path = run_playwright_and_capture(
            project_path, test_code, actual_port, verification_script
        )
        if not screenshot_path:
            return False, "Failed to capture screenshot — Playwright could not connect.", None

        client = genai.Client(api_key=gemini_key)
        verified, reason = gemini_verify_screenshot(client, screenshot_path, bug_summary)
        return verified, reason, screenshot_path
    finally:
        stop_local_server(proc)


def pack_project_context(root_path):
    """Recursively reads code files from the directory."""
    project_context = ""
    file_count = 0
    
    # Handle both relative and absolute paths safely
    root_path = os.path.abspath(root_path)

    for root, dirs, files in os.walk(root_path):
        dirs[:] = [d for d in dirs if d not in IGNORED_DIRS]
        for file in files:
            _, ext = os.path.splitext(file)
            if ext.lower() in ALLOWED_EXTENSIONS:
                full_path = os.path.join(root, file)
                rel_path = os.path.relpath(full_path, root_path)
                try:
                    with open(full_path, "r", encoding="utf-8") as f:
                        content = f.read()
                    project_context += f"--- START OF FILE: {rel_path} ---\n{content}\n--- END OF FILE: {rel_path} ---\n\n"
                    file_count += 1
                except:
                    pass
    return project_context, file_count


def extract_json_from_response(text: str) -> dict:
    """Extract a JSON object from a response that may contain <thought> tags."""
    # Strip all <thought> blocks
    cleaned = re.sub(r'<thought>.*?</thought>', '', text, flags=re.DOTALL).strip()
    # Try ```json fenced block first
    fence_match = re.search(r'```(?:json)?\s*(\{.*?\})\s*```', cleaned, re.DOTALL)
    if fence_match:
        return json.loads(fence_match.group(1))
    # Fall back to outermost { ... }
    start = cleaned.find('{')
    end = cleaned.rfind('}')
    if start != -1 and end > start:
        return json.loads(cleaned[start:end + 1])
    raise ValueError("No JSON object found in model response")


# --- SCHEMAS ---
class Event(BaseModel):
    timestamp: str
    action: str

class CodeFix(BaseModel):
    file_name: str
    culprit_lines: str
    explanation: str
    corrected_code_block: str = Field(description="The COMPLETE new file content.")
    reproduction_test_code: str = Field(
        default="",
        description="A strictly typed Playwright test script (.spec.ts) that replicates the user's "
        "journey from the video and asserts the expected state after the fix. "
        "The test should be self-contained and ready to run."
    )
    verification_capture_script: str = Field(
        default="",
        description="A standalone Node.js script using require('playwright') that launches headless "
        "Chromium, navigates to http://localhost:PORT, performs the SAME user actions observed in "
        "the video (e.g. clicking buttons, filling forms), waits for the result, then calls "
        "page.screenshot({ path: 'SCREENSHOT_PATH', fullPage: true }) to capture the post-interaction "
        "state. Use the literal placeholder PORT for the port number and SCREENSHOT_PATH for the "
        "output file path — they will be replaced at runtime. The script must be self-contained, "
        "end with browser.close(), and wrapped in an async IIFE."
    )

class BugFixReport(BaseModel):
    visual_events: List[Event]
    bug_summary: str
    diagnosis: CodeFix
    user_commentary_summary: str = Field(
        default="",
        description="Summary of the user's spoken audio commentary if present in the video. "
        "Include inferred intent, frustration levels, and verbal claims. "
        "Leave empty if no audio or no relevant speech is detected."
    )

# --- STREAMLIT UI ---
st.set_page_config(page_title="SessionSolve", layout="wide", page_icon="🛠️")

st.title("🛠️ SessionSolve: Autonomous Visual Debugger")

# --- SIDEBAR: MODE SELECTION ---
with st.sidebar:
    st.header("⚙️ Configuration")
    gemini_key = st.text_input("Gemini API Key", value=DEFAULT_API_KEY, type="password")
    
    st.divider()
    
    mode = st.radio("Operation Mode", ["Local File Patching", "GitHub Autonomous Agent"])
    
    # Initialize all mode-specific variables with defaults
    project_root: str = "./dummy_project"
    repo_url: str | None = None
    github_token: str | None = None
    target_branch: str = "main"

    if mode == "Local File Patching":
        st.info("Directly modifies files on your disk.")
        project_root = st.text_input("Local Project Path", value="./dummy_project")
        repo_url = None
        github_token = None
    else:
        st.info("Clones repo, fixes bug, creates PR.")
        github_token = st.text_input("GitHub Token (Classic)", type="password")
        repo_url = st.text_input("Repository URL", value="https://github.com/username/repo")
        target_branch = st.text_input("Target Branch", value="main")

# --- MAIN AREA ---
st.subheader("1. Input Data")

col1, col2 = st.columns([1, 1])

with col1:
    uploaded_file = st.file_uploader("Upload Bug Video (MP4)", type=["mp4", "mov"])

with col2:
    if uploaded_file:
        st.caption("📽️ Video Preview")
        st.video(uploaded_file) # <--- This adds the player!

# --- PHASE 1: DIAGNOSE (Common to both modes) ---
if st.button("🔍 1. Analyze & Diagnose", type="primary", disabled=not (uploaded_file and gemini_key)):
    
    status = st.empty()
    video_path = None # Initialize variable for cleanup safety
    working_dir: str | None = None
    is_temp_dir = False

    try:
        # 1. PREPARE SOURCE CODE
        if mode == "Local File Patching":
            if not os.path.exists(project_root):
                st.error(f"Path not found: {project_root}")
                st.stop()
            working_dir = project_root
            is_temp_dir = False
            status.info(f"📂 Scanning local files in {working_dir}...")
        else:
            status.info("⬇️ Cloning repository...")
            working_dir = clone_repo(repo_url)
            is_temp_dir = True

        # 2. PACK CONTEXT
        code_context, count = pack_project_context(working_dir)
        if count == 0:
            st.error("No code files found!")
            st.stop()
            
        # 3. GEMINI ANALYSIS
        status.info(f"🧠 Analyzing {count} files + video with Gemini 3...")
        client = genai.Client(api_key=gemini_key)
        
        # --- FIXED: Create Temp Video File ---
        # We create a temporary file that persists just long enough for the upload
        assert uploaded_file is not None, "No video file uploaded"
        with tempfile.NamedTemporaryFile(delete=False, suffix=".mp4") as tmp_video:
            tmp_video.write(uploaded_file.getbuffer())
            video_path = tmp_video.name
        
        try:
            video_file = client.files.upload(file=video_path)
            
            while video_file.state and video_file.state.name == "PROCESSING":
                time.sleep(1)
                video_file = client.files.get(name=video_file.name or "")

            prompt = (
                "You are a Senior DevOps Engineer and Multimodal Debugger.\n\n"
                "## ANALYSIS RULES\n"
                "1. Watch AND Listen to the video carefully.\n"
                "   - Visual events: clicks, scrolls, UI state changes, errors, layout shifts.\n"
                "   - Audio: if commentary exists, infer intent / frustration; cross-ref with visuals.\n"
                "     If no audio, rely solely on visuals.\n"
                "2. Read the code context to locate the logic error.\n"
                "3. Conflict Resolution: if speech conflicts with visuals, trust visuals.\n"
                "   Note discrepancies in user_commentary_summary.\n"
                "4. Populate user_commentary_summary ONLY when relevant speech is detected.\n"
                "5. corrected_code_block = the FULL fixed file content (not a diff).\n"
                "6. reproduction_test_code = self-contained Playwright .spec.ts:\n"
                "   import from '@playwright/test', use test()/expect(), navigate, replicate\n"
                "   video actions, assert correct state.\n"
                "7. verification_capture_script = standalone Node.js script using require('playwright'):\n"
                "   launch headless Chromium → navigate to http://localhost:PORT → perform the SAME\n"
                "   user actions from the video → page.screenshot({ path: 'SCREENSHOT_PATH',\n"
                "   fullPage: true }). Use literal PORT and SCREENSHOT_PATH as placeholders.\n"
                "   End with browser.close(), wrap in async IIFE.\n\n"
                "## OUTPUT FORMAT\n"
                "Output a single JSON object (NO markdown fences,\n"
                "NO extra text) with this exact schema:\n"
                '{"visual_events": [{"timestamp": "…", "action": "…"}], '
                '"bug_summary": "…", '
                '"diagnosis": {"file_name": "…", "culprit_lines": "…", '
                '"explanation": "…", "corrected_code_block": "FULL file", '
                '"reproduction_test_code": "full .spec.ts", '
                '"verification_capture_script": "full Node.js script"}, '
                '"user_commentary_summary": "summary or empty string"}'
            )

            # --- LIVE OPERATIONS CONSOLE (main area two-column layout) ---
            st.divider()
            ops_left, ops_right = st.columns([3, 2])

            with ops_right:
                st.caption("🎬 Bug Video (Reference)")
                st.video(uploaded_file)

            with ops_left:
                thoughts_status = st.status("🧠 Reasoning Engine (Live)", expanded=True)

            thought_texts: list[str] = []
            accumulated_json = ""

            thoughts_status.write("🎬 Watching video & analyzing visual frames...")
            thoughts_status.write(f"📂 Reading {count} source files...")

            for chunk in client.models.generate_content_stream(
                model="gemini-3-flash-preview",
                contents=[video_file, prompt, code_context],
                config=types.GenerateContentConfig(
                    thinking_config=types.ThinkingConfig(
                        include_thoughts=True,
                    ),
                ),
            ):
                if (
                    chunk.candidates
                    and chunk.candidates[0].content
                    and chunk.candidates[0].content.parts
                ):
                    for part in chunk.candidates[0].content.parts:
                        if getattr(part, 'thought', False) and part.text:
                            thought_text = part.text.strip()
                            if thought_text:
                                thought_texts.append(thought_text)
                                thoughts_status.write(f"💭 {thought_text}")
                        elif part.text:
                            accumulated_json += part.text

            # Extract structured JSON from response
            try:
                result = json.loads(accumulated_json)
            except json.JSONDecodeError:
                result = extract_json_from_response(accumulated_json)
            diag = result['diagnosis']

            # Add audio detection indicator to thought trail
            commentary = result.get('user_commentary_summary', '')
            if commentary:
                audio_msg = f'🎤 Audio Detected: User said "{commentary}"'
                thought_texts.append(audio_msg)
                thoughts_status.write(f"✅ {audio_msg}")
            else:
                thoughts_status.write("🔇 No audio commentary detected — relying on visual evidence only.")

            thoughts_status.write(f"🔍 Reasoning about `{diag['file_name']}`...")
            thoughts_status.write(f"✅ Diagnosis complete — bug identified in `{diag['file_name']}`")
            thoughts_status.update(label="✅ Reasoning Complete — Root Cause Found", state="complete", expanded=False)

            # Persist thoughts for re-display across reruns
            st.session_state['agent_thoughts'] = thought_texts

            # 4. CAPTURE ORIGINAL CODE (For Diff)
            target_file_full_path = os.path.join(working_dir, diag['file_name'])
            if os.path.exists(target_file_full_path):
                with open(target_file_full_path, 'r') as f:
                    original_code = f.read()
            else:
                original_code = "// File not found in source"

            # 5. SAVE STATE
            st.session_state['diagnosis'] = result
            st.session_state['original_code'] = original_code
            status.success("Diagnosis Complete!")

        finally:
            # --- CLEANUP: Remove temp video file ---
            if video_path and os.path.exists(video_path):
                os.remove(video_path)
                print(f"Cleaned up temp video: {video_path}")

    except Exception as e:
        status.error(f"Error: {e}")
    
    finally:
        # --- CLEANUP: Remove temp repo directory if we cloned it ---
        if working_dir and is_temp_dir and os.path.exists(working_dir):
            shutil.rmtree(working_dir)
            print(f"Cleaned up temp repo: {working_dir}")

# --- PHASE 2: DISPLAY & EXECUTE ---
if 'diagnosis' in st.session_state:
    data = st.session_state['diagnosis']
    diag = data['diagnosis']
    
    # ============================================================
    # TOP: SUCCESS BANNER
    # ============================================================
    st.divider()
    st.success(f"✅ **Bug Identified & Fix Generated:** {data['bug_summary']}")
    st.info(f"**Root Cause:** {diag['explanation']}")

    # Audio indicator
    commentary = data.get('user_commentary_summary', '')
    if commentary:
        st.info(f"🎤 **Audio Detected:** User said: *\"{commentary}\"*")
    else:
        st.caption("🔇 No audio commentary detected — diagnosis based on visual evidence only.")

    # ============================================================
    # MIDDLE: REASONING TRACE (collapsible replay)
    # ============================================================
    if st.session_state.get('agent_thoughts'):
        with st.status("🧠 Agent Reasoning Trace (click to expand)", expanded=False, state="complete"):
            for _thought in st.session_state['agent_thoughts']:
                st.markdown(f"✅ {_thought}")

    # ============================================================
    # CODE DIFF
    # ============================================================
    st.divider()
    st.subheader("💻 Code Diff")
    c1, c2 = st.columns(2)
    with c1:
        st.caption(f"🔴 Original: `{diag['file_name']}`")
        st.code(st.session_state['original_code'], language='javascript')
    with c2:
        st.caption("🟢 ✨ Autonomous Fix by SessionSolve")
        st.code(diag['corrected_code_block'], language='javascript')

    # ============================================================
    # REGRESSION TEST
    # ============================================================
    test_code = diag.get('reproduction_test_code', '')
    if test_code:
        st.divider()
        st.subheader("🧪 Generated Regression Test")
        st.success("🛡️ **Deterministic Reproduction Script Created** — this test replicates the exact user journey from the video to prevent regression.")
        st.caption("`tests/bug-repro.spec.ts`")
        st.code(test_code, language='typescript')

    st.divider()
    
    # --- BRANCHING ACTION ---
    if mode == "Local File Patching":
        if st.button("💾 Apply Fix & Verify Locally"):
            patch_status = st.empty()
            try:
                # Re-verify path exists
                full_path = os.path.join(project_root, diag['file_name'])
                if not os.path.exists(full_path):
                    st.error("File not found locally. Did the path change?")
                else:
                    # Backup
                    with open(full_path + ".bak", "w", encoding="utf-8") as f:
                        f.write(st.session_state['original_code'])
                    # Overwrite
                    with open(full_path, "w", encoding="utf-8") as f:
                        f.write(diag['corrected_code_block'])
                    
                    # Write regression test file if generated
                    test_code = diag.get('reproduction_test_code', '')
                    if test_code:
                        tests_dir = os.path.join(project_root, "tests")
                        os.makedirs(tests_dir, exist_ok=True)
                        test_path = os.path.join(tests_dir, "bug-repro.spec.ts")
                        with open(test_path, "w", encoding="utf-8") as f:
                            f.write(test_code)
                    
                    patch_status.success(f"Patched `{full_path}`! (Backup created)")

                    # --- VISUAL VERIFICATION ---
                    if test_code and gemini_key:
                        st.divider()
                        verif_status = st.status("🔬 Visual Verification", expanded=True)
                        verif_status.write("🖥️ Starting local dev server...")
                        verif_status.write("📸 Replaying user actions & capturing screenshot...")
                        patch_status.info("🔬 Running visual verification — starting local server...")
                        abs_project = os.path.abspath(project_root)
                        v_script = diag.get('verification_capture_script', '')
                        verified, reason, screenshot = run_visual_verification(
                            abs_project, test_code, data['bug_summary'], gemini_key,
                            verification_script=v_script
                        )

                        if screenshot and os.path.exists(screenshot):
                            st.session_state['verification_screenshot'] = screenshot

                        if verified:
                            verif_status.write(f"✅ {reason}")
                            verif_status.update(label="🔬 Visual Verification — PASSED", state="complete", expanded=False)
                            patch_status.empty()
                            st.balloons()
                            st.divider()
                            st.subheader("📸 Visual Verification — PASSED")
                            st.success("✅ **Fix Verified Visually**")
                            st.markdown(f"> **Gemini 3 Analysis:** *{reason}*")
                            if screenshot and os.path.exists(screenshot):
                                st.image(screenshot, caption="📸 fix_verification.png — Visual Proof of Fix", width='stretch')
                        else:
                            verif_status.write(f"⚠️ {reason}")
                            verif_status.update(label="🔬 Visual Verification — FAILED", state="error", expanded=False)
                            patch_status.empty()
                            st.divider()
                            st.subheader("📸 Visual Verification — FAILED")
                            st.warning("⚠️ **Verification did not confirm the fix.**")
                            st.markdown(f"> **Gemini 3 Analysis:** *{reason}*")
                            if screenshot and os.path.exists(screenshot):
                                st.image(screenshot, caption="📸 fix_verification.png — Post-fix state (verification failed)", width='stretch')
                    else:
                        st.balloons()
            except Exception as e:
                st.error(f"Patch failed: {e}")

    else: # GitHub Mode
        if st.button(f"🚀 Create Pull Request in {get_repo_name(repo_url)}"):
            if not github_token:
                st.error("GitHub Token required!")
                st.stop()
                
            status = st.empty()
            status.info("🔄 Initializing Git Agent...")
            
            try:
                # 1. Fresh Clone
                repo_dir = clone_repo(repo_url, github_token)
                repo = git.Repo(repo_dir)
                
                # 2. Branch
                branch_name = f"fix/sessionsolve-{int(time.time())}"
                repo.create_head(branch_name).checkout()
                
                # 3. Apply code fix
                file_path = os.path.join(repo_dir, diag['file_name'])
                with open(file_path, "w", encoding="utf-8") as f:
                    f.write(diag['corrected_code_block'])
                
                files_to_add = [diag['file_name']]
                
                # 3b. Write regression test file if generated
                test_code = diag.get('reproduction_test_code', '')
                test_rel_path = "tests/bug-repro.spec.ts"
                if test_code:
                    tests_dir = os.path.join(repo_dir, "tests")
                    os.makedirs(tests_dir, exist_ok=True)
                    test_path = os.path.join(tests_dir, "bug-repro.spec.ts")
                    with open(test_path, "w", encoding="utf-8") as f:
                        f.write(test_code)
                    files_to_add.append(test_rel_path)

                # --- VISUAL VERIFICATION (pre-push) ---
                verification_passed = False
                verification_reason = ""
                screenshot_path = None

                if test_code and gemini_key:
                    st.divider()
                    verif_status = st.status("🔬 Visual Verification", expanded=True)
                    verif_status.write("📦 Installing dependencies...")
                    status.info("🔬 Running visual verification before push...")
                    # Install deps if needed for the cloned repo
                    pkg_json = os.path.join(repo_dir, "package.json")
                    if os.path.exists(pkg_json):
                        subprocess.run(
                            ["npm", "install"], cwd=repo_dir,
                            capture_output=True, text=True, timeout=60
                        )

                    verif_status.write("🖥️ Starting local dev server...")
                    verif_status.write("📸 Replaying user actions & capturing screenshot...")

                    verification_passed, verification_reason, screenshot_path = \
                        run_visual_verification(
                            repo_dir, test_code,
                            data['bug_summary'], gemini_key,
                            verification_script=diag.get('verification_capture_script', '')
                        )

                    if verification_passed:
                        verif_status.write(f"✅ {verification_reason}")
                        verif_status.update(label="🔬 Visual Verification — PASSED", state="complete", expanded=False)
                        status.info(f"✅ Verification passed: {verification_reason}")
                    else:
                        verif_status.write(f"⚠️ {verification_reason}")
                        verif_status.update(label="🔬 Visual Verification — FAILED", state="error", expanded=False)
                        st.warning(f"⚠️ Visual verification failed: {verification_reason}")

                # 4. Push (proceed regardless — log warning if verification failed)
                repo.index.add(files_to_add)
                repo.index.commit(f"fix: {data['bug_summary']}\n\nReasoning: {diag['explanation']}")
                status.info("⬆️ Pushing changes...")
                repo.remotes.origin.push(branch_name)
                
                # 5. PR
                auth = Auth.Token(github_token) 
                g = Github(auth=auth)
                
                pr_body = f"## ✨ Autonomous Fix by SessionSolve\n{diag['explanation']}"
                if test_code:
                    pr_body += (
                        f"\n\n## Regression Test\n"
                        f"I have generated a regression test (`{test_rel_path}`) based on the video "
                        f"evidence to ensure this bug never returns."
                    )
                if verification_passed:
                    pr_body += (
                        "\n\n## ✅ Visual Verification\n"
                        "A post-fix screenshot was captured and verified by Gemini as **PASSING**. "
                        "See attached screenshot below as visual proof of fix.\n\n"
                        f"**Verification:** {verification_reason}"
                    )
                elif test_code and gemini_key:
                    pr_body += (
                        "\n\n## ⚠️ Visual Verification\n"
                        f"Visual verification did not confirm the fix: {verification_reason}\n"
                        "Manual review is recommended."
                    )
                
                gh_repo = g.get_repo(str(get_repo_name(repo_url)))
                pr = gh_repo.create_pull(
                    title=f"fix: {data['bug_summary']}",
                    body=pr_body,
                    head=branch_name,
                    base=target_branch
                )

                # 6. Attach verification screenshot as a PR comment if available
                if screenshot_path and os.path.exists(screenshot_path) and verification_passed:
                    try:
                        # Upload screenshot to the repo as an asset in the PR branch
                        with open(screenshot_path, "rb") as img_f:
                            img_content = img_f.read()
                        # Create the file in the repo on the fix branch
                        gh_repo.create_file(
                            "fix_verification.png",
                            "chore: add visual verification screenshot",
                            img_content,
                            branch=branch_name
                        )
                        screenshot_url = f"https://raw.githubusercontent.com/{get_repo_name(repo_url)}/{branch_name}/fix_verification.png"
                        pr.create_issue_comment(
                            f"## 📸 Visual Proof of Fix\n\n"
                            f"![fix_verification]({screenshot_url})\n\n"
                            f"**Gemini says:** {verification_reason}"
                        )
                    except Exception as img_err:
                        pr.create_issue_comment(
                            f"## 📸 Visual Verification\n\n"
                            f"Screenshot upload failed ({img_err}), but Gemini verified: {verification_reason}"
                        )
                
                status.success(f"PR Created: {pr.html_url}")
                st.link_button("View PR", pr.html_url)

                # Show verification screenshot in Streamlit UI too
                if screenshot_path and os.path.exists(screenshot_path):
                    st.divider()
                    if verification_passed:
                        st.subheader("📸 Visual Verification — PASSED")
                        st.success("✅ **Fix Verified Visually**")
                        st.markdown(f"> **Gemini 3 Analysis:** *{verification_reason}*")
                        st.image(screenshot_path, caption="📸 fix_verification.png — Visual Proof of Fix", width='stretch')
                    else:
                        st.subheader("📸 Visual Verification — FAILED")
                        st.warning("⚠️ **Verification did not confirm the fix.**")
                        st.markdown(f"> **Gemini 3 Analysis:** *{verification_reason}*")
                        st.image(screenshot_path, caption="📸 fix_verification.png — Post-fix state (verification failed)", width='stretch')
                
                shutil.rmtree(repo_dir)

            except Exception as e:
                st.error(f"Git failed: {e}")
                repo_dir_val = locals().get('repo_dir')
                if repo_dir_val and os.path.exists(repo_dir_val):
                    shutil.rmtree(repo_dir_val)
