"""COSMOS design system. Keyed containers own layout; native widgets own behavior."""

def load_css():
    return '''<style>
:root {
 --cos-bg:#0b1019; --cos-panel:#111925; --cos-raised:#172231;
 --cos-border:#273447; --cos-text:#e9eff7; --cos-muted:#9aaabe;
 --cos-blue:#78aaff; --cos-cyan:#7dd6de; --cos-green:#75c9a3;
 --cos-amber:#e5b56b; --cos-red:#ee9399; --cos-radius:16px;
}
.stApp {background:var(--cos-bg); color:var(--cos-text); font-family:Inter,'Segoe UI',sans-serif;}
/* never dim the page while the app works (Streamlit fades "stale" elements during a rerun); the live status line
   says what is happening instead */
[data-stale="true"], .stale-element, [data-testid="stAppViewBlockContainer"] [data-stale] {
 opacity:1 !important; transition:none !important; filter:none !important;}
[data-testid="stMainBlockContainer"] {max-width:1200px; padding:2.5rem 3.5rem 3rem;}
h1,h2,h3 {font-family:Inter,"Segoe UI",sans-serif; letter-spacing:-.035em; font-weight:600;}
h1 {font-size:2.2rem;} h2 {font-size:1.5rem;} h3 {font-size:1.1rem;}
p {line-height:1.75;} [data-testid="stCaptionContainer"] {color:var(--cos-muted);}
[data-testid="stSidebar"] {background:var(--cos-panel); border-right:1px solid var(--cos-border);}
[data-testid="stSidebar"] [data-testid="stVerticalBlock"] {gap:.65rem;}
[data-testid="stSidebar"] button {text-align:left; justify-content:flex-start;}
.brand {display:flex; align-items:center; gap:12px; padding:8px 0 30px; font-size:15px; font-weight:650; letter-spacing:.02em; line-height:1.25;}
.brand small {display:block; font-size:8px; font-weight:500; letter-spacing:.13em; color:var(--cos-muted); margin-top:5px;}
.brand-mark,.orbit-mark {display:grid; place-items:center; background:linear-gradient(135deg,#20364e,#152334); color:var(--cos-cyan); border:1px solid #39556e;}
.brand-mark {width:38px; height:38px; flex:0 0 38px; border-radius:12px; font-size:23px;}
.eyebrow,.nav-pills-label {font-size:10px; font-weight:650; letter-spacing:.18em; color:var(--cos-muted); text-transform:uppercase;}
.nav-pills-label {margin:14px 0 8px;}
.welcome {text-align:center; max-width:800px; margin:7vh auto 22px;}
.orbit-mark {width:64px; height:64px; border-radius:21px; font-size:36px; margin:0 auto 30px; box-shadow:0 0 60px #31587822;}
.welcome h1 {font-size:clamp(2rem,4vw,3.4rem); line-height:1.16; margin:18px 0; font-weight:550; letter-spacing:-.055em;}
.welcome-accent {color:var(--cos-cyan);}
/* wide charts scroll sideways inside their own box instead of being squeezed */
[class*="st-key-chartscroll_"] {overflow-x:auto; overflow-y:hidden; padding-bottom:6px;}
.data-source-banner {position:fixed; top:0; left:0; right:0; z-index:1000100; height:34px; line-height:34px; margin:0; padding:0 14px; font-size:13px; font-weight:600; color:#2b1d00; background:#f2c14e; text-align:center; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; box-shadow:0 2px 8px rgba(0,0,0,.35);}
/* while the banner is shown, everything else starts below it (the banner stays on screen when scrolling) */
/* Streamlit's top bar (Deploy, menu) is hidden; only the sidebar open/close control is kept */
[data-testid="stHeader"] {background:transparent !important; height:0 !important; min-height:0 !important; overflow:visible !important;}
[data-testid="stToolbar"] {background:transparent !important; pointer-events:none;}
[data-testid="stExpandSidebarButton"] {pointer-events:auto;}
[data-testid="stAppDeployButton"], [data-testid="stMainMenu"], [data-testid="stDecoration"], [data-testid="stStatusWidget"] {display:none !important;}
body:has(.data-source-banner) [data-testid="stExpandSidebarButton"], body:has(.data-source-banner) [data-testid="stSidebarCollapsedControl"] {margin-top:34px;}
body:has(.data-source-banner) [data-testid="stSidebar"] {top:34px; height:calc(100vh - 34px);}
body:has(.data-source-banner) [data-testid="stAppViewContainer"] {padding-top:34px;}
.welcome p {color:var(--cos-muted); font-size:15px; margin:0 auto;}
.st-key-welcome_composer {max-width:760px; margin:0 auto;}
.page-heading {padding:12px 0 24px; border-bottom:1px solid var(--cos-border); margin-bottom:20px;}
.page-heading h1 {margin:8px 0 4px; padding:0;}
.page-heading p {margin:0; color:var(--cos-muted); font-size:14px;}
[data-testid="stChatInput"] {border:1px solid #3b4c63; border-radius:20px; background:var(--cos-raised); box-shadow:0 8px 28px #0002; padding:8px;}
[data-testid="stChatInput"]:focus-within {border-color:var(--cos-blue); box-shadow:0 0 0 3px #78aaff18;}
[data-testid="stChatInput"] textarea {font-size:15px;}
[data-testid="stBottom"] > div {background:var(--cos-bg);}
[data-testid="stChatMessage"] {background:transparent; border-radius:var(--cos-radius); padding:22px 16px; gap:16px;}
[data-testid="stChatMessage"]:has(.cos-user-marker) {background:#1b2b40; border:1px solid #30445d; margin-left:auto; width:fit-content; max-width:86%; padding:14px 20px;}
/* a new question is scrolled to the top (presentation.scroll_to_new_question): clear of the fixed banner; its frame takes no space */
[data-testid="stChatMessage"]:has(.cos-user-marker) {scroll-margin-top:84px;}
.st-key-cos_scroll_to_question {position:absolute; width:0; height:0; overflow:hidden; margin:0; padding:0;}
[data-testid="stChatMessageContent"] {min-width:0; overflow-wrap:anywhere;}
[data-testid="stChatMessageContent"] p {line-height:1.8;}
[data-testid="stChatMessageAvatarAssistant"] {background:#203749; color:var(--cos-cyan);}
[data-testid="stMetric"] {background:var(--cos-panel); border:1px solid var(--cos-border); border-radius:14px; padding:18px;}
[data-testid="stMetricValue"] {font-size:1.8rem; letter-spacing:-.04em; font-variant-numeric:tabular-nums;}
[data-testid="stMetricLabel"] {color:var(--cos-muted); font-size:12px;}
[data-testid="stForm"],.st-key-parameter_panel {background:var(--cos-panel); border:1px solid var(--cos-border); border-radius:20px; padding:24px;}
.st-key-login_shell,.st-key-login_shell_busy {max-width:440px; margin:6vh auto 0;}
.st-key-login_shell .page-heading,.st-key-login_shell_busy .page-heading {border:0; text-align:center; margin:0;}
.st-key-login_shell .brand,.st-key-login_shell_busy .brand {justify-content:center;}
.st-key-login_shell [data-testid="stForm"] {box-shadow:0 25px 80px #0003; padding:30px;}
.sign-in-cover {position:fixed; inset:0; z-index:1000200; background:var(--cos-bg);}
.sign-in-cover-body {max-width:440px; margin:calc(6vh + 60px) auto 0; padding:0 16px;}
.sign-in-cover .page-heading {border:0; text-align:center; margin:0;}
.sign-in-cover .brand {justify-content:center; margin-bottom:24px;}
.st-key-session_expired_note {animation:cos-hide-note 0s linear 10s forwards;}
@keyframes cos-hide-note {to {visibility:hidden; height:0; min-height:0; margin:0; padding:0; overflow:hidden;}}
[data-testid="stTextInput"] input,[data-testid="stDateInput"] input {min-height:44px;}
[data-baseweb="input"],[data-baseweb="select"] > div {border-radius:10px;}
[data-baseweb="input"]:focus-within {box-shadow:0 0 0 2px #78aaff25;}
.stButton button,.stDownloadButton button,[data-testid="stFormSubmitButton"] button {border-radius:10px; min-height:42px; border-color:var(--cos-border); transition:background .16s,border-color .16s; font-weight:500;}
.stButton button:hover,.stDownloadButton button:hover {border-color:#6e92bd; background:#203148;}
button[kind="primary"],button[kind="primaryFormSubmit"] {background:#8ab7ff; color:#0b1728; border-color:#8ab7ff;}
button[kind="primary"]:hover,button[kind="primaryFormSubmit"]:hover {background:#a3c7ff; color:#0b1728;}
.cos-user-marker {display:none;}
button:focus-visible {outline:2px solid var(--cos-cyan); outline-offset:3px;}
[data-testid="stTabs"] [data-baseweb="tab-list"] {gap:24px; border-bottom:1px solid var(--cos-border);}
[data-testid="stTabs"] button {font-size:13px;}
[data-testid="stExpander"],[data-testid="stDataFrame"],[data-testid="stPlotlyChart"] {border-radius:14px; overflow:hidden;}
[data-testid="stPlotlyChart"] {border:1px solid var(--cos-border); background:var(--cos-panel); padding:8px;}
.processing {display:flex; align-items:center; gap:10px; color:var(--cos-muted); font-size:13px; padding:12px 0;}
.processing span {width:7px; height:7px; border-radius:50%; background:var(--cos-cyan); animation:breathe 1.6s ease-in-out infinite;}
@keyframes breathe {50% {opacity:.35;}}
.machine-status-card,.analysis-card,.admin-console-banner {background:var(--cos-panel); border:1px solid var(--cos-border); border-radius:16px; padding:22px; margin:8px 0;}
.machine-status-card {min-height:145px; transition:border-color .18s;}
.machine-status-card:hover {border-color:#52708e;}
.machine-id {font-size:11px; color:var(--cos-muted); margin-bottom:8px;}
.machine-name {font-size:18px; font-weight:600; overflow-wrap:anywhere;}
.status-badge {display:inline-flex; align-items:center; gap:8px; font-size:10px; letter-spacing:.08em; border-radius:6px; padding:7px 10px; margin-top:18px; background:#ffffff08; color:var(--cos-muted);}
.status-dot {width:6px; height:6px; background:currentColor; border-radius:50%;}
.status-running,.status-ok {color:var(--cos-green);}.status-idle {color:var(--cos-amber);}.status-off,.status-err {color:var(--cos-red);}
.rec-pill {display:block; padding:12px 16px; border-left:2px solid var(--cos-cyan); background:var(--cos-panel); margin:8px 0; font-size:14px;}
hr {border-color:var(--cos-border);}
@media(max-width:900px) {[data-testid="stMainBlockContainer"] {padding:2rem 1.5rem;} .welcome {margin-top:3vh;}}
@media(max-width:640px) {[data-testid="stMainBlockContainer"] {padding:5rem 1rem 1.5rem;} .welcome h1 {font-size:2rem;} .welcome p {font-size:14px;} .desktop-break {display:none;} [data-testid="stHorizontalBlock"] {flex-wrap:wrap;} [data-testid="stHorizontalBlock"] > [data-testid="stColumn"] {min-width:min(100%,240px); flex:1 1 240px;} [data-testid="stChatMessage"] {padding:14px 4px;} [data-testid="stChatMessage"]:has(.cos-user-marker) {max-width:95%;} .st-key-login_shell {margin-top:0;} .st-key-login_shell [data-testid="stForm"] {padding:20px;}}
@media(prefers-reduced-motion:reduce) {*,*::before,*::after {animation:none!important; transition:none!important; scroll-behavior:auto!important;}}
</style>'''
