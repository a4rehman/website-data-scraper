import html

import streamlit as st
import pandas as pd
import json
import time
import threading
import uuid
from typing import Any, Dict

import config
from scraper.engine import UniversalScrapingEngine
from scraper.ai_processor import summarize_scraped_data_with_ai
from scraper.utils import logger, validate_safe_url
from scraper.job_store import (
    JobStatusStore,
    STATE_QUEUED,
    STATE_FETCHING,
    STATE_DISCOVERING,
    STATE_COMPLETED,
    STATE_COMPLETED_WITH_ERRORS,
    STATE_CANCELLED,
    STATE_FAILED,
)
from scraper.browser_manager import check_browser_available

# Set page layout and config
st.set_page_config(
    page_title="Universal E-Commerce Product Extractor",
    page_icon="🛍️",
    layout="wide",
    initial_sidebar_state="expanded"
)

# Custom Styling
st.markdown("""
<style>
    .main-header {
        font-size: 2.2rem;
        font-weight: 700;
        background: linear-gradient(90deg, #4f46e5, #06b6d4);
        -webkit-background-clip: text;
        -webkit-text-fill-color: transparent;
        margin-bottom: 0.2rem;
    }
    .sub-header {
        font-size: 1.05rem;
        color: #6b7280;
        margin-bottom: 1.5rem;
    }
    .analysis-card {
        background-color: rgba(79, 70, 229, 0.06);
        border: 1px solid rgba(79, 70, 229, 0.25);
        border-radius: 10px;
        padding: 1.2rem;
        margin-top: 1rem;
        margin-bottom: 1.5rem;
    }
    .metric-badge {
        display: inline-block;
        padding: 0.25rem 0.6rem;
        border-radius: 6px;
        font-size: 0.85rem;
        font-weight: 600;
    }
    .badge-success { background: #dcfce7; color: #166534; }
    .badge-warning { background: #fef3c7; color: #92400e; }
    .badge-info { background: #e0e7ff; color: #3730a3; }
    .badge-danger { background: #fee2e2; color: #991b1b; }
</style>
""", unsafe_allow_html=True)

# Initialize Session State.
# IMPORTANT: background worker threads must NEVER write st.session_state directly
# (it is not thread-safe). Workers publish status to JobStatusStore instead;
# the UI polls the store on each rerun.
if "active_job_id" not in st.session_state:
    st.session_state.active_job_id = None
if "url_analysis" not in st.session_state:
    st.session_state.url_analysis = None
if "last_url" not in st.session_state:
    st.session_state.last_url = ""
if "last_scrape_results" not in st.session_state:
    st.session_state.last_scrape_results = None
if "ai_summary_result" not in st.session_state:
    st.session_state.ai_summary_result = None
if "current_job_paths" not in st.session_state:
    st.session_state.current_job_paths = None
if "preset_url" not in st.session_state:
    st.session_state.preset_url = ""

# Title Header
st.markdown('<div class="main-header">Universal E-Commerce Product Scraper</div>', unsafe_allow_html=True)
st.markdown('<div class="sub-header">Extract structured product catalogs, variants, pricing, and images from any e-commerce website URL</div>', unsafe_allow_html=True)

# ---------------------------------------------------------------------------
# Sidebar Controls
# ---------------------------------------------------------------------------
st.sidebar.header("⚙️ Extraction Settings")

max_products_val = st.sidebar.number_input(
    "Max Products to Extract",
    min_value=1,
    max_value=1000,
    value=20,
    step=5,
    help="Limit the total number of products to discover and scrape"
)

request_delay_val = st.sidebar.slider(
    "Request Delay (seconds)",
    min_value=0.2,
    max_value=5.0,
    value=float(config.REQUEST_DELAY),
    step=0.2,
    help="Polite rate limiting delay between consecutive requests"
)

# Browser availability health check (cached per process; explicit diagnostic)
browser_diag = check_browser_available()
if browser_diag.get("available"):
    use_browser_val = st.sidebar.toggle(
        "Use Headless Browser (Playwright)",
        value=True,
        help="Required for dynamic JavaScript SPAs (e.g. Temu, Shein, React/Vue storefronts)"
    )
    st.sidebar.caption("✅ Chromium available")
else:
    st.sidebar.toggle(
        "Use Headless Browser (Playwright)",
        value=False,
        disabled=True,
        help="Browser unavailable — see diagnostic below",
    )
    use_browser_val = False
    st.sidebar.warning(
        f"⚠️ Headless browser unavailable: {browser_diag.get('message', 'Chromium not installed')}"
        " Static HTML/JSON extraction will still run."
    )

st.sidebar.markdown("---")
st.sidebar.subheader("Fields & Feature Toggles")
extract_images_val = st.sidebar.checkbox("Extract High-Res Images", value=True)
extract_variants_val = st.sidebar.checkbox("Extract Variant Matrix (Size/Color)", value=True)
extract_descriptions_val = st.sidebar.checkbox("Extract Full Descriptions", value=True)
resume_val = st.sidebar.checkbox("Resume Previous Scrape State", value=False)

st.sidebar.markdown("---")
st.sidebar.subheader("🤖 AI Processing (OpenRouter / OpenAI)")
ai_api_key = st.sidebar.text_input("API Key (Optional)", type="password", help="Optional API Key for AI catalog summarization")
ai_model_name = st.sidebar.selectbox("AI Model", ["openai/gpt-3.5-turbo", "anthropic/claude-3-haiku", "google/gemini-flash-1.5"], index=0)

st.sidebar.markdown("---")

# Quick Sample Links
st.sidebar.subheader("💡 Example URLs")
if st.sidebar.button("👗 Temu Listing Sample", use_container_width=True):
    st.session_state.preset_url = "https://www.temu.com/pk-en/womens-clothing-o3-28.html"
if st.sidebar.button("🛍️ Tehzeeb Libas Catalog", use_container_width=True):
    st.session_state.preset_url = "https://tehzeeblibas.com/collections/all"
if st.sidebar.button("📦 WooCommerce Store Sample", use_container_width=True):
    st.session_state.preset_url = "https://woocommerce.com/products/"

# ---------------------------------------------------------------------------
# Main URL Input & Analysis Section
# ---------------------------------------------------------------------------
default_url = st.session_state.get("preset_url", "")
url_input = st.text_input(
    "Paste Product / Category / Collection / Search URL:",
    value=default_url,
    placeholder="e.g. https://www.temu.com/pk-en/womens-clothing-o3-28.html or https://example.com/products/item-1"
)

# Detect URL change and clear old state if needed (Phase 10)
if url_input != st.session_state.last_url:
    st.session_state.last_url = url_input
    st.session_state.url_analysis = None
    st.session_state.ai_summary_result = None

# Detect whether the active job is still running by polling the job store
# (never rely on a worker thread flipping a session-state flag).
active_job_id = st.session_state.get("active_job_id")
active_status: Dict[str, Any] = JobStatusStore.get(active_job_id) if active_job_id else {}
scraping_in_progress = bool(active_job_id) and not JobStatusStore.is_terminal(active_job_id)

col_act1, col_act2, col_act3 = st.columns([2, 2, 3])

with col_act1:
    analyze_btn = st.button("🔍 Analyze URL", use_container_width=True, disabled=scraping_in_progress)

with col_act2:
    start_btn = st.button("🚀 Start Extraction", use_container_width=True, disabled=scraping_in_progress or not url_input.strip())

with col_act3:
    stop_btn = st.button("⏸ Stop / Cancel", use_container_width=True, disabled=not scraping_in_progress)

# URL Analysis Execution (Phase 2, 5, 12)
if analyze_btn:
    cleaned_url = url_input.strip()
    if not cleaned_url:
        st.warning("Please enter a target URL to analyze.")
    else:
        is_safe, reason = validate_safe_url(cleaned_url)
        if not is_safe:
            st.error(f"⚠️ Security / URL Error: {reason}")
        else:
            with st.spinner("Analyzing target URL and detecting platform architecture..."):
                try:
                    engine = UniversalScrapingEngine()
                    analysis = engine.analyze_url(cleaned_url)
                    st.session_state.url_analysis = analysis
                except Exception as e:
                    st.error(f"Unable to analyze URL: {e}")

# Display Analysis Card if available
if st.session_state.url_analysis:
    # Values derive from the pasted URL and are rendered as raw HTML below
    an = {k: html.escape(v) if isinstance(v, str) else v for k, v in st.session_state.url_analysis.items()}
    if "error" in an:
        st.error(f"URL Analysis Warning: {an['error']}")
    else:
        st.markdown(f"""
        <div class="analysis-card">
            <h4 style="margin-top:0; color:#4f46e5;">🌐 Website Analysis Result</h4>
            <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 12px; font-size: 0.95rem;">
                <div><strong>Target Domain:</strong><br/><code>{an.get('domain', 'N/A')}</code></div>
                <div><strong>Detected Platform:</strong><br/><span class="metric-badge badge-info">{an.get('platform', 'N/A')}</span></div>
                <div><strong>Detected Page Type:</strong><br/><span class="metric-badge badge-success">{an.get('page_type', 'N/A')}</span></div>
                <div><strong>Extraction Engine:</strong><br/><code>{an.get('adapter_name', 'Generic')}</code></div>
            </div>
            <div style="margin-top: 10px; font-size: 0.9rem; color: #4b5563;">
                <strong>Strategy:</strong> {an.get('extraction_method', 'Standard Multi-Strategy')} &nbsp;|&nbsp; 
                <strong>Browser JS Rendering:</strong> {'⚡ Required' if an.get('requires_js') else '✅ Not strictly required'}
            </div>
        </div>
        """, unsafe_allow_html=True)

# ---------------------------------------------------------------------------
# Background Scraping Task Runner
# ---------------------------------------------------------------------------
def run_scrape_worker(target_url, max_p, delay, browser, imgs, vars_flag, descs, resume_flag, job_id):
    """
    Runs the scraping engine in a daemon thread.
    Publishes ALL status updates to the thread-safe JobStatusStore —
    never touches st.session_state (which is not thread-safe).
    """
    engine = UniversalScrapingEngine()

    def update_progress(data: Dict[str, Any]):
        # The engine already writes to the job store; this callback keeps
        # legacy progress_callback contract working for callers that log.
        JobStatusStore.append_log(job_id, f"{data.get('state', '')}: {data.get('status', '')}")

    JobStatusStore.update(job_id, state=STATE_QUEUED, status="Queued — starting worker thread...")

    try:
        results = engine.scrape_url(
            url=target_url,
            max_products=max_p,
            request_delay=delay,
            use_browser=browser,
            extract_images=imgs,
            extract_variants=vars_flag,
            extract_descriptions=descs,
            resume=resume_flag,
            progress_callback=update_progress,
            stop_event=JobStatusStore.cancel_event(job_id),
            job_id=job_id
        )
        # The engine sets a terminal state; stash paths/results for the UI
        # via the job store so the next rerun can pick them up.
        JobStatusStore.update(
            job_id,
            result_success=bool(results.get("success")),
            result_message=results.get("message", ""),
            job_paths=results.get("job_paths"),
            stats=results.get("stats", {}),
        )
        if results.get("job_paths"):
            JobStatusStore.update(job_id, job_paths=results["job_paths"])
    except Exception as e:
        logger.error(f"Scraping thread error: {type(e).__name__}: {e}")
        JobStatusStore.update(
            job_id,
            state=STATE_FAILED,
            status=f"Failed: {type(e).__name__}: {e}",
            error=str(e),
        )

if start_btn:
    cleaned_url = url_input.strip()
    if cleaned_url and not scraping_in_progress:
        is_safe, reason = validate_safe_url(cleaned_url)
        if not is_safe:
            st.error(f"⚠️ Access Blocked: {reason}")
        else:
            # Generate new job ID for this scrape — isolates all state from
            # any previous job, preventing stale status bleed-over.
            job_id = uuid.uuid4().hex[:12]
            st.session_state.ai_summary_result = None
            st.session_state.last_scrape_results = None
            st.session_state.active_job_id = job_id
            # Otherwise a failed run would display the previous store's results
            st.session_state.current_job_paths = None
            JobStatusStore.create_job(job_id, url=cleaned_url)
            JobStatusStore.update(job_id, state=STATE_QUEUED, status="Queued — preparing scrape...")

            worker_thread = threading.Thread(
                target=run_scrape_worker,
                args=(
                    cleaned_url,
                    max_products_val,
                    request_delay_val,
                    use_browser_val,
                    extract_images_val,
                    extract_variants_val,
                    extract_descriptions_val,
                    resume_val,
                    job_id,
                ),
                daemon=True
            )
            worker_thread.start()
            st.rerun()

if stop_btn and active_job_id:
    JobStatusStore.request_cancel(active_job_id)
    st.warning("Stop requested. Finishing current item and preserving partial results...")

# ---------------------------------------------------------------------------
# Live Status & Metrics Section
# ---------------------------------------------------------------------------
st.markdown("---")
st.subheader("📊 Live Status & Metrics")

# Poll the thread-safe job store for the active job's live status.
status = active_status if active_job_id else {}
state = status.get("state", STATE_QUEUED if not active_job_id else "")
status_text = status.get("status", "Idle" if not active_job_id else "Queued")
current_product = status.get("current_product", "")
progress_count = status.get("progress_count", 0)
total_target = status.get("total_target", 0)
extracted_count = status.get("extracted", 0)
failed_count = status.get("failed", 0)
duplicates_count = status.get("duplicates", 0)
discovered_count = status.get("discovered", 0)
elapsed = status.get("elapsed_seconds", 0.0)
job_error = status.get("error", "")
job_paths = status.get("job_paths") or st.session_state.get("current_job_paths")

# Keep session paths in sync for the preview/export tabs
if job_paths and job_paths != st.session_state.get("current_job_paths"):
    st.session_state.current_job_paths = job_paths

status_col1, status_col2 = st.columns([3, 1])
with status_col1:
    if state == STATE_FAILED or job_error:
        st.error(f"**Status [{state or 'Failed'}]:** {status_text}")
    elif state == STATE_CANCELLED:
        st.warning(f"**Status [Cancelled]:** {status_text}")
    elif state == STATE_COMPLETED_WITH_ERRORS:
        st.warning(f"**Status [Completed with errors]:** {status_text}")
    elif state in (STATE_COMPLETED,):
        st.success(f"**Status [Completed]:** {status_text}")
    elif active_job_id and not JobStatusStore.is_terminal(active_job_id):
        st.info(f"**Status [{state or 'Queued'}]:** {status_text}")
    else:
        st.info(f"**Status:** {status_text if active_job_id else 'Idle — awaiting a scrape'}")

with status_col2:
    if active_job_id and not JobStatusStore.is_terminal(active_job_id):
        st.warning("⚡ Scraping active...")
    else:
        st.success("✅ System ready")

# Progress display: indeterminate during discovery (total unknown),
# determinate once the total is known.
if active_job_id and not JobStatusStore.is_terminal(active_job_id):
    if state in (STATE_DISCOVERING, STATE_FETCHING, STATE_QUEUED) or total_target == 0:
        st.progress(0.0, text="Discovering products… (total unknown — indeterminate)")
    else:
        total = total_target if total_target > 0 else 1
        pct = min(progress_count / total, 1.0)
        st.progress(pct, text=f"{int(pct * 100)}% — {progress_count} / {total_target}")
    st.caption(
        f"Current: **{current_product or '—'}** | "
        f"Processed: **{progress_count} / {total_target or '?'}** | "
        f"Extracted: **{extracted_count}** | "
        f"Failed: **{failed_count}** | "
        f"Duplicates: **{duplicates_count}** | "
        f"Elapsed: **{elapsed:.1f}s**"
    )
elif active_job_id and JobStatusStore.is_terminal(active_job_id) and (extracted_count or failed_count or discovered_count):
    # Post-completion summary line
    st.caption(
        f"Final — Discovered: **{discovered_count}** | Extracted: **{extracted_count}** | "
        f"Failed: **{failed_count}** | Duplicates: **{duplicates_count}** | "
        f"Elapsed: **{elapsed:.1f}s**"
    )

# Calculate metrics from job store stats (preferred) or report file fallback
discovered_val = discovered_count
scraped_val = extracted_count
failed_val = failed_count
dupes_val = duplicates_count
missing_price_val = 0
missing_img_val = 0

if active_job_id and status.get("stats"):
    s = status["stats"]
    discovered_val = s.get("discovered", discovered_val)
    scraped_val = s.get("scraped", scraped_val)
    failed_val = s.get("failed", failed_val)
    dupes_val = s.get("duplicates_removed", dupes_val)
    missing_price_val = s.get("missing_price", 0)
    missing_img_val = s.get("missing_image", 0)
else:
    # Use job-specific paths if available, otherwise fall back to defaults
    report_path = None
    if job_paths and "report" in job_paths:
        report_path = job_paths["report"]
    elif config.REPORT_TXT_PATH.exists():
        report_path = config.REPORT_TXT_PATH

    if report_path and report_path.exists():
        try:
            report_text = report_path.read_text(encoding="utf-8")
            for line in report_text.splitlines():
                if "Total Products Discovered:" in line:
                    discovered_val = int(line.split(":")[-1].strip())
                elif "Total Products Extracted:" in line or "Total Products Scraped:" in line:
                    scraped_val = int(line.split(":")[-1].strip())
                elif "Total Failed" in line:
                    failed_val = int(line.split(":")[-1].strip())
                elif "Duplicates Removed:" in line:
                    dupes_val = int(line.split(":")[-1].strip())
                elif "Products Missing Price:" in line:
                    missing_price_val = int(line.split(":")[-1].strip())
                elif "Products Missing Image:" in line:
                    missing_img_val = int(line.split(":")[-1].strip())
        except Exception:
            pass

m_col1, m_col2, m_col3, m_col4, m_col5, m_col6 = st.columns(6)
m_col1.metric("Discovered", discovered_val)
m_col2.metric("Extracted", scraped_val)
m_col3.metric("Failed", failed_val)
m_col4.metric("Duplicates", dupes_val)
m_col5.metric("Missing Img", missing_img_val)
m_col6.metric("Missing Price", missing_price_val)

# ---------------------------------------------------------------------------
# Data Preview & Downloads Tabs
# ---------------------------------------------------------------------------
st.markdown("---")
st.subheader("📦 Results & Dataset Preview")

tab_preview, tab_json, tab_ai, tab_report, tab_logs = st.tabs([
    "📊 Product Table Preview",
    "🔍 Structured JSON View",
    "🤖 AI Insights & Summary",
    "📄 Data Quality Report",
    "📜 Live Scraper Logs"
])

with tab_preview:
    # Use job-specific CSV path if available
    csv_path = None
    if st.session_state.current_job_paths and "csv" in st.session_state.current_job_paths:
        csv_path = st.session_state.current_job_paths["csv"]
    elif config.UNIVERSAL_CSV_PATH.exists():
        csv_path = config.UNIVERSAL_CSV_PATH
    elif config.FINAL_CSV_PATH.exists():
        csv_path = config.FINAL_CSV_PATH
    
    if csv_path and csv_path.exists() and csv_path.stat().st_size > 50:
        try:
            df = pd.read_csv(csv_path, encoding="utf-8-sig")
            st.write(f"Displaying **{len(df)}** extracted products:")
            
            preview_cols = [
                c for c in [
                    "product_name", "price", "sale_price", "original_price", "compare_at_price",
                    "discount_percentage", "price_source", "currency",
                    "brand", "category", "availability", "variant_count", "main_image", "product_url"
                ] if c in df.columns
            ]
            st.dataframe(
                df[preview_cols] if preview_cols else df,
                use_container_width=True,
                hide_index=True
            )
        except Exception as e:
            st.error(f"Could not load preview table: {e}")
    else:
        st.info("No scraped dataset available yet. Paste a URL and click 'Start Extraction' above.")

with tab_json:
    json_path = None
    if st.session_state.current_job_paths and "json" in st.session_state.current_job_paths:
        json_path = st.session_state.current_job_paths["json"]
    elif config.UNIVERSAL_JSON_PATH.exists():
        json_path = config.UNIVERSAL_JSON_PATH
    
    if json_path and json_path.exists() and json_path.stat().st_size > 10:
        try:
            with open(json_path, "r", encoding="utf-8") as jf:
                raw_json = json.load(jf)
                st.write(f"Structured JSON tree ({len(raw_json)} items):")
                st.json(raw_json[:5] if len(raw_json) > 5 else raw_json)
        except Exception as e:
            st.error(f"Could not parse JSON dataset: {e}")
    else:
        st.info("No JSON dataset generated yet.")

with tab_ai:
    st.write("### 🤖 AI Catalog Insights")
    if st.button("✨ Generate AI Catalog Analysis", key="btn_ai_gen"):
        json_path = None
        if st.session_state.current_job_paths and "json" in st.session_state.current_job_paths:
            json_path = st.session_state.current_job_paths["json"]
        elif config.UNIVERSAL_JSON_PATH.exists():
            json_path = config.UNIVERSAL_JSON_PATH
        
        if json_path and json_path.exists() and json_path.stat().st_size > 10:
            with st.spinner("Analyzing catalog text with AI..."):
                try:
                    with open(json_path, "r", encoding="utf-8") as jf:
                        products_data = json.load(jf)
                    summary_text = "\n".join([
                        f"Title: {p.get('product_name')} | Price: {p.get('price')} {p.get('currency')} | Category: {p.get('category')} | Brand: {p.get('brand')}"
                        for p in products_data[:20]
                    ])
                    ai_res = summarize_scraped_data_with_ai(summary_text, api_key=ai_api_key, model=ai_model_name)
                    st.session_state.ai_summary_result = ai_res
                except Exception as e:
                    st.error(f"AI summarization failed: {e}")
        else:
            st.warning("No scraped data available to analyze yet. Please run an extraction first.")

    if st.session_state.ai_summary_result:
        res = st.session_state.ai_summary_result
        if res.get("success"):
            data = res.get("data", {})
            st.success(f"**{data.get('title')}** ({data.get('business_type')})")
            st.write(f"**Summary:** {data.get('summary')}")
            if data.get("key_highlights"):
                st.write("**Key Highlights:**")
                for h in data["key_highlights"]:
                    st.markdown(f"- {h}")
        else:
            st.error(f"AI Analysis Notice: {res.get('error')}")

with tab_report:
    report_path = None
    if st.session_state.current_job_paths and "report" in st.session_state.current_job_paths:
        report_path = st.session_state.current_job_paths["report"]
    elif config.REPORT_TXT_PATH.exists():
        report_path = config.REPORT_TXT_PATH
    
    if report_path and report_path.exists():
        st.code(report_path.read_text(encoding="utf-8"), language="text")
    else:
        st.info("No quality report available yet.")

with tab_logs:
    log_path = None
    if st.session_state.current_job_paths and "logs" in st.session_state.current_job_paths:
        log_path = st.session_state.current_job_paths["logs"]
    elif config.LOG_FILE_PATH.exists():
        log_path = config.LOG_FILE_PATH
    
    if log_path and log_path.exists():
        try:
            log_lines = log_path.read_text(encoding="utf-8").splitlines()
            st.code("\n".join(log_lines[-40:]), language="text")
        except Exception:
            st.info("Logs empty.")
    else:
        st.info("No logs generated yet.")

# ---------------------------------------------------------------------------
# Download Center (Phase 11)
# ---------------------------------------------------------------------------
st.markdown("---")
st.subheader("📥 Export Center")

# Determine paths from current job or fallback
csv_path = None
if st.session_state.current_job_paths and "csv" in st.session_state.current_job_paths:
    csv_path = st.session_state.current_job_paths["csv"]
elif config.UNIVERSAL_CSV_PATH.exists():
    csv_path = config.UNIVERSAL_CSV_PATH
elif config.FINAL_CSV_PATH.exists():
    csv_path = config.FINAL_CSV_PATH

json_path = None
if st.session_state.current_job_paths and "json" in st.session_state.current_job_paths:
    json_path = st.session_state.current_job_paths["json"]
elif config.UNIVERSAL_JSON_PATH.exists():
    json_path = config.UNIVERSAL_JSON_PATH

report_path = None
if st.session_state.current_job_paths and "report" in st.session_state.current_job_paths:
    report_path = st.session_state.current_job_paths["report"]
elif config.REPORT_TXT_PATH.exists():
    report_path = config.REPORT_TXT_PATH

log_path = None
if st.session_state.current_job_paths and "logs" in st.session_state.current_job_paths:
    log_path = st.session_state.current_job_paths["logs"]
elif config.LOG_FILE_PATH.exists():
    log_path = config.LOG_FILE_PATH

d_col1, d_col2, d_col3, d_col4 = st.columns(4)

with d_col1:
    if csv_path and csv_path.exists() and csv_path.stat().st_size > 10:
        st.download_button(
            label="📥 Download CSV Dataset",
            data=csv_path.read_bytes(),
            file_name="products.csv",
            mime="text/csv",
            use_container_width=True
        )
    else:
        st.button("📥 Download CSV", disabled=True, use_container_width=True)

with d_col2:
    if json_path and json_path.exists() and json_path.stat().st_size > 10:
        st.download_button(
            label="📥 Download JSON Dataset",
            data=json_path.read_bytes(),
            file_name="products.json",
            mime="application/json",
            use_container_width=True
        )
    else:
        st.button("📥 Download JSON", disabled=True, use_container_width=True)

with d_col3:
    if report_path and report_path.exists():
        st.download_button(
            label="📄 Download Scrape Report",
            data=report_path.read_bytes(),
            file_name="scrape_report.txt",
            mime="text/plain",
            use_container_width=True
        )
    else:
        st.button("📄 Download Report", disabled=True, use_container_width=True)

with d_col4:
    if log_path and log_path.exists():
        st.download_button(
            label="📜 Download Log File",
            data=log_path.read_bytes(),
            file_name="scraper.log",
            mime="text/plain",
            use_container_width=True
        )
    else:
        st.button("📜 Download Logs", disabled=True, use_container_width=True)

# ---------------------------------------------------------------------------
# Auto-Refresh: poll the job store every 2s while the active job is non-terminal.
# Placed at the very end so all UI elements render before the sleep/rerun cycle.
# ---------------------------------------------------------------------------
if active_job_id and not JobStatusStore.is_terminal(active_job_id):
    time.sleep(2)
    st.rerun()
