"""
Cloud Account Migration - desktop app.
Start it with Start.bat (Windows) or:  python -m streamlit run app.py
"""
import os
import platform as _os
import subprocess
import sys
import threading
import time
from dataclasses import asdict
from pathlib import Path

import pandas as pd
import streamlit as st
from dotenv import load_dotenv

from core import engine, profiles
from core.certs import use_system_certificates
from core.registry import available, load

load_dotenv()                         # optional: values from .env are used as starting values
use_system_certificates()             # company networks: also trust the certificates Windows trusts
st.set_page_config(page_title="Cloud Account Migration", page_icon=":material/move_up:", layout="wide")

SIDES = {"SRC": "Old account (expiring)", "TGT": "New account"}
SELECTABLE = {"database": "DATABASES", "container": "CONTAINERS"}   # kinds the user can tick at backup time
STATUS_COLORS = {"OK": "#d6f5dd", "FAILED": "#ffd9d9", "MANUAL": "#fff1c2", "SKIPPED": "#e8e8e8"}
OUT = "Migration_Backups"


# ----------------------------------------------------------------------------- helpers
def conn_cls(platform):
    return load(platform)


def init_values(platform):
    """Starting values: what's in session, else .env / environment, else the field default."""
    key = f"vals_{platform}"
    if key not in st.session_state:
        cls = conn_cls(platform)
        st.session_state[key] = {
            side: {f.key: os.getenv(f"{side}_{cls.env_prefix}_{f.key}", f.default) or ""
                   for f in cls.fields if side in f.sides}
            for side in SIDES}
    return st.session_state[key]


def apply_env(platform, extra=None):
    """Hand the form values to the engine (it reads SRC_*/TGT_* settings)."""
    cls = conn_cls(platform)
    for side, kv in st.session_state[f"vals_{platform}"].items():
        for k, v in kv.items():
            var = f"{side}_{cls.env_prefix}_{k}"
            if v:
                os.environ[var] = str(v)
            else:
                os.environ.pop(var, None)
    for var, v in (extra or {}).items():
        if v:
            os.environ[var] = str(v)
        else:
            os.environ.pop(var, None)


def results_table(results):
    df = pd.DataFrame([asdict(r) for r in results])
    if df.empty:
        st.info("Nothing to show.")
        return
    df = df.drop(columns=["action", "detail", "fix"], errors="ignore")   # shown in the sections above
    df = df.rename(columns={"status": "Status", "kind": "Type", "name": "Name", "message": "Details"})
    st.dataframe(df.style.map(lambda v: f"background-color:{STATUS_COLORS.get(v, '')}", subset=["Status"]),
                 width="stretch", hide_index=True)


def _lang(cmd: str) -> str:
    return "bash" if cmd.lstrip().startswith(("az ", "#")) else "sql"


def todo_list(results, title="Things you still need to do"):
    """Manual items, each with its exact command in a copy box."""
    items = [r for r in results if r.status == "MANUAL"]
    if not items:
        return
    st.subheader(title)
    for r in items:
        st.markdown(f":orange[●] **{r.name}** - {r.message}")
        if r.action:
            st.code(r.action, language=_lang(r.action))


def failures(results, title="What failed and how to fix it"):
    """Every failure: what failed, why (full message on request) and how to fix it."""
    items = [r for r in results if r.status == "FAILED"]
    if not items:
        return
    st.subheader(f"{title} ({len(items)})")
    for i, r in enumerate(items):
        with st.container(border=True):
            st.markdown(f":red[●] **{r.kind}: {r.name}**")
            st.markdown(f"**Why:** {r.message}")
            if r.fix:
                st.markdown(f"**How to fix:** {r.fix}")
            if r.action:
                st.code(r.action, language=_lang(r.action))
            full = r.detail or r.message
            if full:
                with st.expander("Full error message"):
                    err, _, stmt = full.partition(engine.STATEMENT_MARK)
                    st.code(err.strip(), language=None)
                    if stmt:
                        st.caption("Statement that failed - you can run it yourself in the new account:")
                        st.code(stmt.strip(), language="sql")


def remember(op, platform, pkg, results, counts):
    st.session_state[f"last_{op}_{platform}"] = {"pkg": str(pkg), "results": results, "counts": counts,
                                                 "at": time.strftime("%H:%M")}


def show_outcome(op, platform, todo_title="Things you still need to do", only_pkg=None):
    """Results of the last run of this step - still there after visiting other pages."""
    last = st.session_state.get(f"last_{op}_{platform}")
    if not last or (only_pkg and last["pkg"] != str(only_pkg)):
        return
    st.caption(f"Result of the last run at {last['at']} ({Path(last['pkg']).name})")
    summary(last["counts"])
    failures(last["results"])
    todo_list(last["results"], todo_title)
    results_table(last["results"])


def summary(counts):
    cols = st.columns(4)
    for col, (k, label) in zip(cols, (("OK", "Done"), ("FAILED", "Failed"), ("MANUAL", "Needs you"), ("SKIPPED", "Skipped"))):
        col.metric(label, counts.get(k, 0))


# ---- long steps run in the background, so switching pages doesn't stop them ------------------
class Job:
    """One long step (back up / restore / check / undo) running in its own thread."""

    def __init__(self, key, title, fn, pkg=None):
        self.key, self.title, self.pkg = key, title, pkg
        self.logs, self.status, self.result, self.error = [], "running", None, None
        self.started = time.strftime("%H:%M:%S")
        threading.Thread(target=self._run, args=(fn,), daemon=True).start()

    def log(self, msg):
        self.logs.append(str(msg))

    def _run(self, fn):
        try:
            self.result = fn(self.log)
            self.status = "done"
        except Exception as e:                       # shown on the page; the app itself keeps working
            self.error = (str(e).strip().splitlines() or [type(e).__name__])[0]
            self.status = "error"


@st.cache_resource
def jobs() -> dict:
    """Shared by every page and browser tab of this app, so a job survives page switches and refreshes."""
    return {}


def busy():
    return next((j for j in jobs().values() if j.status == "running"), None)


def start_job(key, title, fn, pkg=None):
    if busy():
        st.warning(f"Please wait - '{busy().title}' is still running.")
        return
    jobs()[key] = Job(key, title, fn, pkg)
    st.rerun()                                       # show the progress box straight away


def job_panel(key, op, platform, done_msg):
    """While a step runs: live progress (refreshes by itself). When it finishes: keep its result on the page."""
    job = jobs().get(key)
    if not job:
        return
    if job.status == "running":
        @st.fragment(run_every=2)
        def live():
            j = jobs().get(key)
            if j is None or j.status != "running":
                st.rerun()                           # finished: redraw the page with the results
            with st.status(f"{j.title} - started at {j.started}", expanded=True, state="running"):
                st.caption("It keeps running if you switch to another page - come back any time to see it.")
                for m in j.logs[-25:]:
                    st.write(m)
        live()
        return
    del jobs()[key]
    if job.status == "error":
        st.error(f"{job.title} stopped: {job.error}")
        return
    first, results, counts = job.result
    pkg = job.pkg or first
    remember(op, platform, pkg, results, counts)
    st.success(done_msg(pkg) if callable(done_msg) else done_msg)


def package_picker(platform, key):
    pkgs = engine.list_packages(OUT, platform)
    if not pkgs:
        st.info("No backups yet. Make one on the **Back up** page first.")
        return None
    labels = {str(p["path"]): f"{p['path'].name}   ·   {p.get('resource_count', '?')} resources   ·   {p.get('created_at', '')}"
              for p in pkgs}
    choice = st.selectbox("Backup to use", list(labels), format_func=labels.get, key=key)
    return Path(choice)


def open_folder(path: Path) -> bool:
    """Open the folder in the computer's file manager (Explorer on Windows)."""
    target = str(path.resolve())
    try:
        if _os.system() == "Windows":
            subprocess.Popen(["explorer", target])              # works even when os.startfile is blocked
        elif _os.system() == "Darwin":
            subprocess.Popen(["open", target])
        else:
            subprocess.Popen(["xdg-open", target])
        return True
    except Exception as e:
        st.warning(f"Couldn't open the folder automatically ({e}). Copy the path below into File Explorer.")
        return False


def collect_aura_queries(log):
    """Open Aura in a browser window (user signs in), read Saved Cypher / tabs. Runs separately from the app."""
    out = Path(OUT) / "_neo4j_queries" / time.strftime("%Y%m%d_%H%M%S")
    proc = subprocess.Popen([sys.executable, "-m", "connectors.neo4j_queries", "capture", str(out)],
                            cwd=str(Path(__file__).resolve().parent), stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
    errors = []
    for line in proc.stdout:
        line = line.strip()
        if not line or line.startswith("DONE"):
            continue
        if line.startswith("ERROR:"):
            errors.append(line[6:].strip())
        elif not line.startswith(("Traceback", "  File", "    ")):
            log(line)
    proc.wait()
    if errors:
        raise RuntimeError(errors[0])
    return out if (out / "queries.json").exists() else None


def show_queries(queries, key):
    """Every saved query with its own copy button, grouped like the Aura Query tool."""
    from connectors import neo4j_queries as nq
    for kind, title in nq.KIND_TITLES.items():
        items = [q for q in queries if q["kind"] == kind]
        if not items:
            continue
        with st.expander(f"{title} ({len(items)})", expanded=kind == "saved"):
            for i, q in enumerate(items, 1):
                st.markdown(f"**{i}. {q.get('name') or '(no name)'}**" + (f"  ·  folder: {q['folder']}" if q.get("folder") else ""))
                st.code(q["cypher"], language="cypher")


@st.dialog("How to get these details", width="large")
def show_guide(text: str):
    st.markdown(text)


# ----------------------------------------------------------------------------- sidebar
with st.sidebar:
    st.title("Cloud Account Migration")
    st.caption("Copy everything from an expiring account into a new one.")
    platform = st.selectbox("Platform", available(), format_func=lambda p: getattr(conn_cls(p), "title", p))
    cls = conn_cls(platform)
    values = init_values(platform)
    page = st.radio("Steps", ["1. Accounts", "2. Back up", "3. Restore", "4. Check", "Backups & reports"],
                    label_visibility="collapsed")
    st.divider()
    if busy():
        st.markdown(f":orange[⏳] **{busy().title}** is running (started {busy().started}). "
                    "You can switch pages; it keeps going.")
    tested = st.session_state.get(f"tested_{platform}", {})
    for side, label in SIDES.items():
        ok = tested.get(side)
        st.markdown(f"{':green[●]' if ok else ':gray[○]'} {label}{' - connected' if ok else ''}")


KEEP = ("restore_pkg", "check_pkg", "report_pkg", "undo_pkg", "sel_", "data_", "mode_")
for _k in list(st.session_state.keys()):
    if isinstance(_k, str) and _k.startswith(KEEP):
        st.session_state[_k] = st.session_state[_k]     # keeps the choice when you come back to the page


# ----------------------------------------------------------------------------- 1. accounts
if page == "1. Accounts":
    st.header("1. Accounts")
    st.write("Enter the login details for the old and the new account. You can save them as a profile for next time.")
    guide = cls.guide_text()
    if guide:
        g1, g2 = st.columns([1, 3])
        if g1.button("How do I get these details?", icon=":material/help:", type="secondary"):
            show_guide(guide)
        g2.caption("First time? It shows where to find every value, what to create first, "
                   "which permissions are needed, and fixes for common errors.")

    if "profile_msg" in st.session_state:
        st.success(st.session_state.pop("profile_msg"))
    with st.expander("Saved profiles", expanded=bool(profiles.list_profiles(platform))):
        c1, c2 = st.columns(2)
        with c1:
            names = profiles.list_profiles(platform)
            pick = st.selectbox("Load a profile", ["-"] + names)
            b1, b2 = st.columns(2)
            if b1.button("Load", disabled=pick == "-"):
                loaded = profiles.load(pick, platform, cls.fields)
                for side in SIDES:
                    values[side].update(loaded.get(side, {}))
                    for fkey, fval in loaded.get(side, {}).items():
                        st.session_state[f"{platform}_{side}_{fkey}"] = fval   # put the values into the form boxes
                st.session_state.pop(f"tested_{platform}", None)
                for side in SIDES:
                    st.session_state.pop(f"testmsg_{platform}_{side}", None)
                st.session_state["profile_msg"] = f"Loaded profile '{pick}'. Click Test connection for each account."
                st.rerun()
            if b2.button("Delete", disabled=pick == "-"):
                profiles.delete(pick, platform, cls.fields)
                st.rerun()
        with c2:
            new_name = st.text_input("Save current details as", placeholder="e.g. snowflake-nov-2026")
            if st.button("Save profile", disabled=not new_name):
                st.success(profiles.save(new_name, platform, cls.fields, values))
            if not profiles.secrets_supported():
                st.caption("No credential store found on this computer, so passwords are not saved in profiles.")

    cols = st.columns(2)
    for col, (side, label) in zip(cols, SIDES.items()):
        with col, st.container(border=True):
            st.subheader(label)
            normal = [f for f in cls.fields if side in f.sides and not f.advanced]
            adv = [f for f in cls.fields if side in f.sides and f.advanced]

            def render(f, side=side):
                k = f"{platform}_{side}_{f.key}"
                if k not in st.session_state:              # first time: start from saved / .env / default value
                    st.session_state[k] = values[side].get(f.key, "") or ""
                label_txt = f.label + (" *" if f.required else "")
                if f.options:
                    opts = list(f.options)
                    if st.session_state[k] not in opts:
                        st.session_state[k] = opts[0]
                    v = st.selectbox(label_txt, opts, key=k, help=f.help or None,
                                     format_func=lambda o: o or "Password (default)")
                else:
                    v = st.text_input(label_txt, key=k, help=f.help or None,
                                      type="password" if f.secret else "default")
                values[side][f.key] = v

            for f in normal:
                render(f)
            if adv:
                with st.expander("Advanced"):
                    for f in adv:
                        render(f)
            if st.button("Test connection", key=f"test_{side}", type="primary"):
                missing = [f.label for f in cls.fields if f.required and side in f.sides and not values[side].get(f.key)]
                if missing:
                    st.error("Please fill in: " + ", ".join(missing))
                else:
                    apply_env(platform)
                    with st.spinner("Connecting ..."):
                        ok, msg = engine.test_connection(platform, side)
                    st.session_state.setdefault(f"tested_{platform}", {})[side] = ok
                    st.session_state[f"testmsg_{platform}_{side}"] = (ok, msg)
                    st.rerun()                      # redraw so the sidebar shows the new status at once
            if f"testmsg_{platform}_{side}" in st.session_state:
                ok, msg = st.session_state[f"testmsg_{platform}_{side}"]
                (st.success if ok else st.error)(msg)


# ----------------------------------------------------------------------------- 2. backup
elif page == "2. Back up":
    st.header("2. Back up the old account")
    st.write("The backup is saved on this computer, so it survives even after the old account is closed.")
    apply_env(platform)

    if st.button("Scan old account"):
        with st.spinner("Scanning ..."):
            try:
                st.session_state[f"inv_{platform}"] = engine.discover(platform, "SRC")
            except Exception as e:
                st.error((str(e).strip().splitlines() or [type(e).__name__])[0])

    inv = st.session_state.get(f"inv_{platform}")
    extra = {}
    if inv:
        counts = pd.Series([r.kind for r in inv]).value_counts().rename_axis("Type").reset_index(name="Found")
        c1, c2 = st.columns([1, 2])
        c1.dataframe(counts, hide_index=True, width="stretch")
        with c2:
            for kind, setting in SELECTABLE.items():
                names = [r.name for r in inv if r.kind == kind]
                if names:
                    k = f"sel_{platform}_{kind}"
                    if k not in st.session_state or not set(st.session_state[k]) <= set(names):
                        st.session_state[k] = names                 # first scan (or a new scan): everything ticked
                    chosen = st.multiselect(f"{kind.title()}s to include", names, key=k)
                    extra[f"SRC_{cls.env_prefix}_{setting}"] = "" if set(chosen) == set(names) else ",".join(chosen)
            if platform == "snowflake":
                st.session_state.setdefault(f"data_{platform}", True)
                data = st.checkbox("Include table data", key=f"data_{platform}")
                extra["SRC_SF_SKIP_DATA"] = "" if data else "true"
        trees = [r for r in inv if r.kind == "database" and r.details.get("tree")]
        if trees:
            st.subheader("What will be migrated")
            picked = set(st.session_state.get(f"sel_{platform}_database", [r.name for r in trees]))
            st.caption("Every database, its schemas and the objects inside them. Databases you untick above are "
                       "greyed out here and won't be copied.")
            for db in trees:
                tree = db.details["tree"]
                n_obj = sum(len(v) for sch in tree.values() for v in sch.values())
                mark = "" if db.name in picked else " (not included)"
                with st.expander(f":material/database: {db.name}  ·  {len(tree)} schema(s), {n_obj} object(s){mark}"):
                    for sch, kinds in tree.items():
                        st.markdown(f":material/folder: **{sch}**" + ("" if kinds else "  · empty"))
                        for kind, objs in kinds.items():
                            st.markdown(f"&emsp;&emsp;**{kind.title()}** ({len(objs)}): " + ", ".join(sorted(objs)))
        with st.expander("Everything found (as a list)"):
            st.dataframe(pd.DataFrame([{"Type": r.kind, "Name": r.name} for r in inv]),
                         hide_index=True, width="stretch")
    else:
        st.caption("Tip: scan first to see everything in the old account and choose what to include. "
                   "Or just press Back up to take everything.")

    collect = False
    if platform == "neo4j":
        from connectors import neo4j_queries as nq
        st.subheader("Your saved queries")
        is_aura = "neo4j.io" in (values["SRC"].get("URI") or "")
        collect = st.checkbox("Also collect my saved queries from Aura (Saved Cypher, open query tabs and history)",
                              value=is_aura, help="Neo4j keeps these with your Aura login, not in the database. "
                              "A browser window opens: sign in to the OLD Aura account and the app reads them for you. "
                              "Only the queries are kept - no passwords or cookies.")
        if collect:
            st.caption("When you press Back up, a browser window opens. Sign in to Aura with the **old** account; "
                       "the app opens the Query tool, reads your queries and closes the window by itself.")
        with st.expander("Already have a file of queries? (optional)"):
            up = st.file_uploader("Saved Cypher export, .cypher, .txt, .json, .csv or .zip", key="neo_q_upload")
            if up is not None:
                tmp = Path(OUT) / "_neo4j_queries" / ("upload_" + time.strftime("%Y%m%d_%H%M%S"))
                tmp.mkdir(parents=True, exist_ok=True)
                f = tmp / Path(up.name).name
                f.write_bytes(up.getvalue())
                qs = nq.read_file(f)
                if qs:
                    nq.save(qs, tmp)
                    st.session_state["neo_q_dir"] = str(tmp)
                    st.success(f"Read {nq.counts_text(nq.load(tmp))} from {up.name}. They'll be added to the backup.")
                else:
                    st.warning("No Cypher queries found in that file.")
        st.divider()

    if st.button("Back up now", type="primary", disabled=bool(busy())):
        if platform == "neo4j":
            extra["SRC_NEO_QUERIES_DIR"] = st.session_state.get("neo_q_dir", "")
        apply_env(platform, extra)

        def do_backup(log, collect=collect, platform=platform):
            if collect:
                log("Collecting your saved queries from Aura - sign in to the OLD account in the browser window ...")
                qdir = collect_aura_queries(log)
                if qdir:
                    os.environ["SRC_NEO_QUERIES_DIR"] = str(qdir)
                    log("Saved queries collected.")
                else:
                    log("No saved queries were collected (the window was closed before any were found). "
                        "The database backup continues; you can back up again to retry.")
            return engine.backup(platform, OUT, log=log)

        start_job(f"backup_{platform}", "Back up", do_backup)
    job_panel(f"backup_{platform}", "backup", platform, lambda pkg: f"Backup saved: {Path(pkg).name}")
    show_outcome("backup", platform, "Before you continue")


# ----------------------------------------------------------------------------- 3. restore
elif page == "3. Restore":
    st.header("3. Restore into the new account")
    apply_env(platform)
    pkg = package_picker(platform, "restore_pkg")
    if pkg:
        mode = "everything"
        if platform == "snowflake":
            st.session_state.setdefault(f"mode_{platform}", "everything")
            mode = st.radio("What to restore", ["everything", "worksheets only"], horizontal=True, key=f"mode_{platform}",
                            help="'worksheets only' copies just your Workspaces files and doesn't touch databases.")
        target = values["TGT"].get("ACCOUNT") or values["TGT"].get("HOST") or "the new account"
        st.warning(f"This rebuilds the backed-up objects in **{target}**. Use a new or empty account - "
                   "existing objects with the same names are replaced.")
        sure = st.checkbox("I understand, restore into the new account")
        if st.button("Restore now", type="primary", disabled=not sure or bool(busy())):
            only = ["workspaces"] if mode == "worksheets only" else None
            start_job(f"restore_{platform}", "Restore", lambda log, pkg=pkg, only=only: engine.restore(pkg, log=log, only=only), pkg)
        job_panel(f"restore_{platform}", "restore", platform, "Restore finished. Next: open **4. Check**.")
        show_outcome("restore", platform, only_pkg=pkg)

        if engine.can_undo(pkg) or st.session_state.get(f"last_undo_{platform}") or f"undo_{platform}" in jobs():
            st.divider()
            st.subheader("Undo restore (disaster recovery)")
            st.write("Didn't go as expected? This puts the new account back the way it was **before** the restore: "
                     "it removes the databases, warehouses, roles, users, monitors and integrations the restore "
                     "added. Anything that was already there is left alone, and the old account is never touched.")
            if engine.can_undo(pkg):
                ok_undo = st.checkbox("I understand - remove what the restore created in the new account",
                                      key="undo_sure")
                if st.button("Undo restore", type="secondary", icon=":material/undo:", disabled=not ok_undo or bool(busy())):
                    start_job(f"undo_{platform}", "Undo restore", lambda log, pkg=pkg: engine.undo_restore(pkg, log=log), pkg)
            job_panel(f"undo_{platform}", "undo", platform,
                      "Undo finished. The new account is back to how it was; you can restore again.")
            show_outcome("undo", platform, "Still to do", only_pkg=pkg)
        if platform == "neo4j":
            from connectors import neo4j_queries as nq
            qs = nq.load(pkg / "neo4j_queries")
            if qs:
                st.subheader(f"Your saved queries ({nq.counts_text(qs)})")
                st.caption("Copied from the old Aura Query tool. Click the copy icon on any query, paste it into "
                           "the new Aura Query tool and save it with the bookmark icon.")
                st.link_button("Open the Aura Query tool", nq.AURA_QUERY, icon=":material/open_in_new:")
                show_queries(qs, "restore")


# ----------------------------------------------------------------------------- 4. check
elif page == "4. Check":
    st.header("4. Check the new account against the backup")
    st.write("Compares every object, row count and a fingerprint of every table's data.")
    apply_env(platform)
    pkg = package_picker(platform, "check_pkg")
    if pkg and st.button("Run check", type="primary", disabled=bool(busy())):
        start_job(f"check_{platform}", "Check", lambda log, pkg=pkg: engine.validate(pkg, log=log), pkg)
    job_panel(f"check_{platform}", "check", platform, "Check finished.")
    last = st.session_state.get(f"last_check_{platform}")
    if pkg and last and last["pkg"] == str(pkg):
        if last["counts"].get("FAILED", 0) == 0:
            st.success("Everything matches.")
        else:
            st.error(f"{last['counts']['FAILED']} difference(s) found - each one is explained below.")
    show_outcome("check", platform, "What to look at", only_pkg=pkg)


# ----------------------------------------------------------------------------- reports
else:
    st.header("Backups & reports")
    pkg = package_picker(platform, "report_pkg")
    if pkg:
        c1, c2 = st.columns([1, 3])
        if c1.button("Open backup folder", icon=":material/folder_open:"):
            if open_folder(pkg):
                st.toast("Opened in File Explorer - check your taskbar if it's behind this window.")
        c2.caption("The backup folder on this computer (you can also paste this into File Explorer):")
        c2.code(str(pkg.resolve()), language=None)
        tabs = [t for t in ("backup", "restore", "validate", "undo") if (pkg / f"report_{t}.md").exists()]
        if tabs:
            for tab, name in zip(st.tabs([{"validate": "Check", "undo": "Undo"}.get(t, t.title()) for t in tabs]), tabs):
                with tab:
                    md = (pkg / f"report_{name}.md").read_text(encoding="utf-8")
                    st.download_button("Download this report", md.encode("utf-8"),
                                       file_name=f"{pkg.name}_report_{name}.md", mime="text/markdown",
                                       icon=":material/download:", key=f"dl_{name}")
                    st.markdown(md)
        else:
            st.info("No reports in this backup yet.")
