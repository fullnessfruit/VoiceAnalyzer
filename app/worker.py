"""Pull voice jobs from the common broker; never open an incoming port."""

from __future__ import annotations

import logging
import os
import sys
import time
from urllib.parse import quote

from app.battery import BatteryShutdown
from app.broker import Broker, BrokerError
from app.config import load_config
from app.diagnostics import error_details, error_summary
from app.enroll import reference_revision
from app.job_cancellation import JobCancelled, check_cancellation, watch_job
from app.match_log import MatchAuditLog
from app.media_result_cache import MediaResultCache
from app.named_match import match_requested, requested_speakers
from app.shared_secret import require_secret
from app.worker_queue import WorkerQueue

logger = logging.getLogger("voiceanalyzer")
_IDLE_LOG_INTERVAL_SEC = 10 * 60


def _record_event(audit, event: str, **fields) -> None:
    # Audit failure must not stop broker recovery or release of a failed job.
    try:
        audit.record(event, **fields)
    except Exception as exc:
        logger.error("voice error audit failed - jobId=%s error=%s", fields.get("jobId"), error_summary(exc))


def run_job(config, job: dict, audit: MatchAuditLog, cache: MediaResultCache | None = None) -> dict:
    if job.get("kind") != "voice":
        raise ValueError("voice worker received a non-voice job")
    names = job.get("names", [])
    selected, skipped = requested_speakers(config, names)
    if not selected:
        return {"found": [], "matches": [], "skippedNames": skipped}
    matches = []
    errors = []
    media_failures = []
    if job.get("analysisOnly"):
        cache = None
    signature = (config, tuple(sorted(selected)), reference_revision(config, selected)) if cache is not None else None
    urls = job.get("mediaUrls", [])
    broker_keys = dict(zip(urls, job.get("mediaCacheKeys", [])))
    for url in dict.fromkeys(urls):
        check_cancellation()
        media_matches = []
        details = None
        error = None
        cached = cache.get((url, signature)) if cache is not None and not job.get("forceAnalysis") else None
        try:
            if cached is None:
                result = match_requested(config, selected, url)
                check_cancellation()
                media_matches = [{**item, "mediaUrl": url} for item in result["matches"]]
                if cache is not None and not result.get("skippedNames"):
                    cache.put((url, signature), media_matches, broker_keys.get(url), job.get("cacheWindows", {}))
            else:
                media_matches = cached
            matches.extend(media_matches)
        except JobCancelled:
            raise
        except Exception as exc:
            check_cancellation()
            details = error_details(exc)
            error = error_summary(exc)
            errors.append(f"{url}: {error}")
            media_failures.append({"mediaUrl": url, "causes": details})
        audit.record("voice_media_result", jobId=job["jobId"], postUrl=job.get("postUrl"),
                     mediaUrl=url, cached=cached is not None, matches=media_matches, errors=[error] if error else [],
                     **({"errorDetail": details} if details is not None else {}))
    if errors and not matches:
        failure = RuntimeError(f"all {len(errors)} media inputs failed")
        failure.diagnostics = {"mediaFailures": media_failures}
        raise failure
    return {"found": list(dict.fromkeys(item["speaker_id"] for item in matches if item["present"])),
            "matches": matches, "skippedNames": skipped,
            "error": None, "warnings": errors}


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    config = load_config()
    broker = Broker(os.environ.get("OCR_BROKER_URL", "http://localhost:3100"), require_secret())
    worker_id = os.environ.get("VOICE_WORKER_ID", f"voiceanalyzer-{os.getpid()}")
    # All claims share the same authenticated connection with the cancellation monitor.
    audit = MatchAuditLog(config.log_dir)
    battery = BatteryShutdown.from_env()
    cache = MediaResultCache()
    verified = False
    queue = WorkerQueue(broker, worker_id)
    next_reply = None
    claim_error_pending = False
    last_idle_log_at = None
    try:
        battery.start()
        _record_event(audit, "voice_worker_started", workerId=worker_id)
        logger.info("voice worker ready - broker=%s workerId=%s batteryThreshold=%s", broker.url, worker_id, battery.percent)
        broker.wait()
        while True:
            job = None
            stage = "claim"
            try:
                if not verified:
                    status = broker.request("GET", "/status")
                    if "voice" not in status.get("kinds", []):
                        raise RuntimeError("update the common broker: voice jobs are not supported")
                    verified = True
                result, next_reply = next_reply, None
                if result is None:
                    result = broker.request("POST", "/claim", queue.claim_request(cache))
                windows = result.get("cacheWindows", {})
                cache.sync(windows)
                if claim_error_pending:
                    _record_event(audit, "voice_broker_recovered", workerId=worker_id)
                    logger.info("voice broker recovered - workerId=%s", worker_id)
                    claim_error_pending = False
                jobs = queue.receive(result)
                if jobs:
                    job = jobs[0]
                    started = time.monotonic()
                    audit.record("voice_job_started", jobId=job["jobId"], postUrl=job.get("postUrl"), names=job.get("names"))
                    logger.info("voice worker job started - jobId=%s", job["jobId"])
                    stage = "analysis"
                    job["cacheWindows"] = windows
                    with watch_job(queue, job):
                        payload = run_job(config, job, audit, cache)
                    payload["elapsedMs"] = round((time.monotonic() - started) * 1000)
                    stage = "result_upload"
                    report_at = time.monotonic()
                    report = dict(payload)
                    if job.get("cancelToken"):
                        report["cancelToken"] = job["cancelToken"]
                    if queue.cursor:
                        report["nextClaim"] = queue.claim_request(cache)
                    reply = broker.request("POST", f"/jobs/{quote(job['jobId'], safe='')}/result", report)
                    queue.last_report = report_at
                    next_reply = reply.get("next")
                    audit.record("voice_job_finished", jobId=job["jobId"], **payload)
                    logger.info("voice worker job finished - jobId=%s elapsedMs=%s foundCount=%s",
                                job["jobId"], payload["elapsedMs"], len(payload.get("found", [])))
                    continue
                now = time.monotonic()
                if last_idle_log_at is None or now - last_idle_log_at >= _IDLE_LOG_INTERVAL_SEC:
                    logger.info("voice worker idle - workerId=%s brokerClaim=empty", worker_id)
                    last_idle_log_at = now
            except JobCancelled:
                logger.info("voice job cancelled - jobId=%s", job["jobId"])
                continue
            except Exception as exc:
                if job and isinstance(exc, BrokerError) and exc.status == 409:
                    logger.info("voice job already retired - jobId=%s", job["jobId"])
                    continue
                if job is None and stage == "claim":
                    claim_error_pending = True
                error = error_summary(exc)
                _record_event(audit, "voice_job_error", jobId=job.get("jobId") if job else None,
                             workerId=worker_id, stage=stage, error=error, errorDetail=error_details(exc))
                logger.error("voice worker failed - jobId=%s stage=%s error=%s", job.get("jobId") if job else "-", stage, error)
                if job:
                    try:
                        failure = {"error": f"{stage}: {error}"}
                        if job.get("cancelToken"):
                            failure["cancelToken"] = job["cancelToken"]
                        broker.request("POST", f"/jobs/{quote(job['jobId'], safe='')}/release", failure)
                        _record_event(audit, "voice_job_released", jobId=job["jobId"], workerId=worker_id, error=error)
                    except Exception as release_error:
                        _record_event(audit, "voice_release_error", jobId=job["jobId"], workerId=worker_id,
                                     error=error_summary(release_error))
                        logger.warning("voice release failed - jobId=%s error=%s", job["jobId"], error_summary(release_error))
            broker.wait()
    finally:
        battery.stopped.set()
        broker.close()
        uncaught = sys.exc_info()[1]
        reason = type(uncaught).__name__ if uncaught is not None else "normal"
        fields = {"workerId": worker_id, "reason": reason}
        if uncaught is not None:
            fields["error"] = error_summary(uncaught)
            fields["errorDetail"] = error_details(uncaught)
        _record_event(audit, "voice_worker_stopped", **fields)
        logger.info("voice worker stopped - workerId=%s reason=%s", worker_id, reason)


if __name__ == "__main__":
    main()
