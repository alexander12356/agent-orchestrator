"""Trusted helper that starts Pi inside a pre-created Windows Job Object.

The Unity worker creates one named job per attempt and keeps the long-lived
handle. This helper opens that job by name, starts Pi suspended, assigns it to
the job before Pi runs any code, then resumes it and waits. On the success path
it writes nothing to stdout/stderr because Pi inherits those pipes and owns the
RPC stream.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pi_adapter import win32_job


def main() -> int:
    if len(sys.argv) < 3:
        print("usage: pi_job_launcher.py JOB_NAME CMD...", file=sys.stderr)
        return 2

    job_name = sys.argv[1]
    command = sys.argv[2:]
    job = None
    process_handle = 0
    thread_handle = 0
    try:
        job = win32_job.PiJob.open(job_name)
        process_handle, thread_handle = win32_job.create_process_in_job(command, job=job)
        # The worker owns the long-lived handle. This helper closes its own so a
        # worker crash still destroys the job and kills the whole Pi tree.
        job.close()
        job = None
        return win32_job.wait_for_process(process_handle)
    except OSError as exc:
        print(f"Pi job launch failed: {exc}", file=sys.stderr)
        return 1
    finally:
        win32_job.close_handle(process_handle)
        win32_job.close_handle(thread_handle)
        if job is not None:
            job.close()


if __name__ == "__main__":
    sys.exit(main())
