"""Streamlit entry point for running Drift on Streamlit Community Cloud."""

from __future__ import annotations

import os
import tempfile
import threading
import uuid
from pathlib import Path

import streamlit as st

# Streamlit's download button keeps its payload in server memory. Keep the
# hosted default smaller than the standalone server's limit.
os.environ.setdefault("DRIFT_MAX_DOWNLOAD_MB", "100")

import drift


st.set_page_config(page_title="Drift", page_icon="🌊", layout="centered")


@st.cache_resource
def initialize_backend() -> bool:
    """Initialize one local job database and worker pool per app process."""
    root = Path(tempfile.gettempdir()) / "drift-streamlit-downloads"
    root.mkdir(parents=True, exist_ok=True)
    drift.DOWNLOAD_ROOT = root
    drift.DB_PATH = root / "drift.sqlite3"
    drift.init_db()
    return True


initialize_backend()


def analyze_url(url: str) -> dict:
    valid, result = drift.validate_public_url(url)
    if not valid:
        raise ValueError(result)
    if drift.yt_dlp is None:
        raise RuntimeError("yt-dlp is not installed.")

    options = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "socket_timeout": 20,
    }
    if drift.CERTIFI_CA:
        options["ca_certs"] = drift.CERTIFI_CA

    with drift.yt_dlp.YoutubeDL(options) as downloader:
        info = downloader.extract_info(url.strip(), download=False)

    heights = sorted(
        {
            int(item["height"])
            for item in info.get("formats", [])
            if item.get("height")
            and item.get("vcodec") not in (None, "none")
            and 144 <= int(item["height"]) <= 2160
        },
        reverse=True,
    )
    return {
        "url": url.strip(),
        "title": info.get("title") or "Public video",
        "platform": drift.detect_platform(url),
        "duration": info.get("duration_string") or "",
        "thumbnail": info.get("thumbnail") or "",
        "qualities": ["best", *[f"{height}p" for height in heights[:8]]],
    }


def create_job(media: dict, quality: str) -> str:
    with drift.DB_LOCK, drift.db() as connection:
        active = connection.execute(
            "SELECT COUNT(*) FROM jobs WHERE status IN ('queued','downloading','processing')"
        ).fetchone()[0]
    if active >= drift.MAX_ACTIVE_JOBS:
        raise RuntimeError("Drift is busy. Wait for an active download to finish and try again.")

    job_id = uuid.uuid4().hex
    timestamp = drift.now()
    job = {
        "id": job_id,
        "status": "queued",
        "phase": "Queued",
        "progress": 0,
        "downloaded_bytes": 0,
        "total_bytes": 0,
        "speed": None,
        "eta": None,
        "url": media["url"],
        "quality": drift.normalize_quality(quality),
        "format": "MP4",
        "platform": media["platform"],
        "title": media["title"][:300],
        "thumbnail": media["thumbnail"][:2000],
        "filename": None,
        "file_size": 0,
        "message": "Your download is queued.",
        "error": None,
        "created_at": timestamp,
        "updated_at": timestamp,
        "completed_at": None,
        "job_dir": None,
        "file_path": None,
        "duration": media["duration"][:100],
    }
    drift.CANCEL_EVENTS[job_id] = threading.Event()
    drift.insert_job(job)
    drift.EXECUTOR.submit(drift.run_download, job_id, media["url"], job["quality"])
    return job_id


def render_terminal_job(job: dict) -> None:
    st.subheader(job.get("title") or "Your download")
    st.caption(f"{job.get('platform', 'Public media')} · {job.get('phase', job['status'])}")
    if job["status"] == "ready" and job.get("file_path"):
        file_path = Path(job["file_path"])
        if file_path.is_file() and file_path.stat().st_size <= drift.MAX_DOWNLOAD_BYTES:
            st.download_button(
                "Save MP4",
                data=file_path.read_bytes(),
                file_name=job.get("filename") or "drift-video.mp4",
                mime="video/mp4",
                use_container_width=True,
            )
        else:
            st.error("The temporary file is no longer available or exceeds the hosted size limit.")
    elif job["status"] == "cancelled":
        st.info("Download cancelled.")
    else:
        st.error(job.get("error") or "The download failed.")


@st.fragment(run_every=1.0)
def render_active_job(job_id: str) -> None:
    job = drift.get_job(job_id)
    if not job:
        st.error("This download has expired. Analyze the link again to restart it.")
        return
    if job["status"] not in {"queued", "downloading", "processing"}:
        st.rerun()

    st.subheader(job.get("title") or "Your download")
    st.caption(f"{job.get('platform', 'Public media')} · {job.get('phase', job['status'])}")
    progress = job.get("progress")
    st.progress(max(0.0, min(1.0, float(progress or 0) / 100)))
    st.write(job.get("message") or "Working…")
    if job.get("total_bytes"):
        st.caption(f"{job['downloaded_bytes']:,} / {job['total_bytes']:,} bytes")

    if st.button("Cancel download", key=f"cancel-{job_id}"):
        event = drift.CANCEL_EVENTS.setdefault(job_id, threading.Event())
        event.set()
        drift.update_job(
            job_id,
            status="cancelled",
            phase="Cancelled",
            message="Cancelling download…",
        )
        st.rerun()
    st.caption("This page refreshes automatically while the download runs.")


st.title("🌊 Drift")
st.write("Prepare a public video link as a compatible MP4.")

hosted_limit_mb = drift.MAX_DOWNLOAD_BYTES // (1024 * 1024)
st.info(
    f"Hosted downloads are limited to {hosted_limit_mb} MB. Files are temporary and may "
    "be removed when the app restarts. Only use media you have permission to download."
)

with st.form("analyze-form"):
    url = st.text_input("Public video URL", placeholder="https://…")
    analyze_clicked = st.form_submit_button("Analyze link", type="primary", use_container_width=True)

if analyze_clicked:
    try:
        with st.spinner("Checking the link…"):
            st.session_state.media = analyze_url(url)
        st.session_state.pop("job_id", None)
    except Exception as exc:
        st.session_state.pop("media", None)
        st.error(drift.clean_error(exc))

media = st.session_state.get("media")
if media:
    st.divider()
    if media.get("thumbnail"):
        st.image(media["thumbnail"], use_container_width=True)
    st.subheader(media["title"])
    st.caption(" · ".join(part for part in (media["platform"], media["duration"]) if part))
    selected_quality = st.selectbox(
        "Quality",
        options=media["qualities"],
        format_func=lambda item: "Best available" if item == "best" else item,
    )
    if st.button("Prepare MP4", type="primary", use_container_width=True):
        try:
            st.session_state.job_id = create_job(media, selected_quality)
            st.rerun()
        except Exception as exc:
            st.error(drift.clean_error(exc))

job_id = st.session_state.get("job_id")
if job_id:
    st.divider()
    current_job = drift.get_job(job_id)
    if current_job and current_job["status"] in {"queued", "downloading", "processing"}:
        render_active_job(job_id)
    elif current_job:
        render_terminal_job(current_job)
    else:
        st.error("This download has expired. Analyze the link again to restart it.")

