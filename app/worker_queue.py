"""Mirror ready voice inputs. Only a separate grant authorizes inference."""

import time


class WorkerQueue:
    def __init__(self, broker, worker_id):
        self.broker = broker
        self.worker_id = worker_id
        self.ready = {}
        self.cursor = ""
        self.last_report = None

    def request(self):
        return {"workerId": self.worker_id, "max": 1, "kinds": ["voice"],
                "watchCancellation": True, "queueCursor": self.cursor}

    def claim_request(self, cache):
        # Only claims return cache windows. The cancellation thread never reads the cache.
        return {**self.request(), "cacheKeys": cache.probe_keys()}

    def receive(self, data, stopped=None):
        grants = []
        while stopped is None or not stopped.is_set():
            for grant in data.get("jobs", []):
                ref = grant.get("queueRef")
                if ref and ref not in self.ready:
                    self.cursor = ""
                    raise RuntimeError(f"missing queue entry for {ref}")
                grants.append({**self.ready[ref], **grant} if ref else grant)
            delta = data.get("queueSync")
            if not delta or delta["reset"]:
                self.ready.clear()
            if not delta:
                self.cursor = ""
                break
            for job_id in delta["remove"]:
                self.ready.pop(job_id, None)
            for job in delta["upsert"]:
                self.ready[job["jobId"]] = job
            self.cursor = delta["cursor"]
            if not delta.get("more"):
                break
            data = self.broker.request("POST", "/queue/sync", self.request())
        return grants

    def next_check(self):
        now = time.monotonic()
        if self.last_report is None:
            return now + 60
        return self.last_report + (int((now - self.last_report) // 60) + 1) * 60

    def watch(self, job, deadline, stopped):
        data = self.broker.request("POST", "/queue/sync", {
            **self.request(), "jobId": job["jobId"], "cancelToken": job["cancelToken"],
            "wait": True, "waitMs": max(1, round((deadline - time.monotonic()) * 1000)),
        })
        if data.get("cancelled"):
            return True
        self.receive(data, stopped)
        return False
